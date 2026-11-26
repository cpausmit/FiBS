#---------------------------------------------------------------------------------------------------
# fibsqueue -- the work queue of a FiBS task, the one interface for engines and tools.
#
#   queue = fibsqueue.FibsQueue(task)    # backend from the task config: [general] queue = file | db
#
# File backend (default):
#   $FIBS_WORK/<list>                     waiting items, one per line (look at it: wc -l, grep, less)
#   $FIBS_WORK/<list base>.running/<id>   items claimed by engine <id> = <host>_<instance>
#   All changes of the waiting list happen under the task's database lock (the same lock the engines
#   and fibsLock.py use) and are written atomically (temporary file + rename), so readers never see a
#   half written list.
#
# Database backend (table Fibs.Queue, created on first use):
#   one row per task and item: waiting -> running -> done | failed, or dropped (left out by a
#   replace). Engines claim with SELECT ... FOR UPDATE SKIP LOCKED and never wait for each other.
#   For looking at files, read only views are refreshed (at most once a minute by the engines):
#   $FIBS_WORK/<list base>.waiting  and  $FIBS_WORK/<list base>.claimed  (<engine> <item> per line)
#
# Both: items an engine had claimed when it died are put back by recover(engine) when it restarts.
#---------------------------------------------------------------------------------------------------
import os,sys,time,socket,hashlib,contextlib,configparser

with open(os.devnull,"w") as _null, contextlib.redirect_stdout(_null):   # dblock talks at import
    import dblock
import MySQLdb

MY_CNF = os.getenv('HOME') + '/.mysql/my.cnf'

def readConfig(task):
    configFile = os.environ.get('FIBS_CFGS','') + '/' + task + '.cfg'
    if not os.path.exists(configFile):
        raise FileNotFoundError('FiBS config does not exist: ' + configFile)
    config = configparser.RawConfigParser()
    config.read(configFile)
    return config

def FibsQueue(task):
    # the queue of the given task, with the backend its configuration asks for
    config = readConfig(task)
    backend = 'file'
    if config.has_option('general','queue'):
        backend = config.get('general','queue').strip()
    if   backend == 'file':
        return FileQueue(task,config)
    elif backend == 'db':
        return DbQueue(task,config)
    raise ValueError('unknown queue backend (use file or db): ' + backend)

#===================================================================================================
class BaseQueue(object):
    '''Names and plain file helpers shared by both backends'''

    def __init__(self,task,config):
        work = os.environ.get('FIBS_WORK')
        self.task = task
        self.backend = ''
        self.script = config.get('general','task')
        listName = config.get('general','list')
        self.listFile = work + '/' + listName
        self.base = work + '/' + (listName[:-5] if listName.endswith('.list') else listName)
        self.lockPath = work + '/' + self.script     # same lock path as fibsEngine.py and fibsLock.py

    def engineId(self,instance):
        return '%s_%s'%(socket.gethostname(),instance)

    def _read(self,path):
        if not os.path.exists(path):
            return []
        with open(path) as fH:
            return [ l.strip() for l in fH.read().split('\n') if l.strip() != '' ]

    def _write(self,path,items):
        tmp = '%s.tmp-%s-%d'%(path,socket.gethostname(),os.getpid())
        with open(tmp,'w') as fH:
            for item in items:
                fH.write(item + '\n')
        os.rename(tmp,path)

    def _unique(self,items,exclude=()):
        seen = set(exclude)
        out = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def runningItems(self):
        return [ item for (t,items) in self.running().values() for item in items ]

    def history(self,hours=24):
        return {}                                  # only the database backend keeps a history

    def snapshot(self,maxAge=60):
        return False                               # the file backend is its own view

#===================================================================================================
class FileQueue(BaseQueue):
    '''Waiting items in the list file, running items in one file per engine'''

    def __init__(self,task,config):
        BaseQueue.__init__(self,task,config)
        self.backend = 'file'
        self.runningDir = self.base + '.running'

    @contextlib.contextmanager
    def locked(self):
        lock = None
        while not lock:
            lock = dblock.dblock(self.lockPath,None).acquire()
            if not lock:
                time.sleep(1)
        try:
            yield
        finally:
            lock.release()

    # -- views
    def waiting(self):
        return self._read(self.listFile)

    def count(self):
        return len(self.waiting())

    def running(self):
        # {engine id: (claimed at, [items])}
        result = {}
        if os.path.isdir(self.runningDir):
            for name in sorted(os.listdir(self.runningDir)):
                path = self.runningDir + '/' + name
                if '.tmp-' in name or not os.path.isfile(path):
                    continue
                items = self._read(path)
                if len(items) > 0:
                    result[name] = (os.path.getmtime(path),items)
        return result

    # -- changes by tools
    def add(self,items):
        # append items that are neither waiting nor running (returns number added)
        with self.locked():
            current = self.waiting()
            new = self._unique(items,exclude=current+self.runningItems())
            if len(new) > 0:
                self._write(self.listFile,current + new)
        return len(new)

    def replace(self,items):
        # make items the complete waiting list, leaving out those already running (returns length)
        with self.locked():
            new = self._unique(items,exclude=self.runningItems())
            self._write(self.listFile,new)
        return len(new)

    # -- engine side
    def claim(self,engine,n):
        # take the first n waiting items and record them as running for this engine
        with self.locked():
            current = self.waiting()
            items = current[:n]
            if len(items) > 0:
                os.makedirs(self.runningDir,exist_ok=True)
                self._write(self.runningDir + '/' + engine,items)
                self._write(self.listFile,current[n:])
        return items

    def done(self,engine,item,rc=0):
        # an item is finished (whatever the result): no longer running
        path = self.runningDir + '/' + engine
        items = [ i for i in self._read(path) if i != item ]
        if len(items) > 0:
            self._write(path,items)
        elif os.path.exists(path):
            os.unlink(path)

    def recover(self,engine):
        # put items this engine had claimed (engine died) back in front of the waiting list
        path = self.runningDir + '/' + engine
        items = self._read(path)
        if len(items) > 0:
            with self.locked():
                current = self.waiting()
                self._write(self.listFile,self._unique(items + current))
                os.unlink(path)
        elif os.path.exists(path):
            os.unlink(path)
        return items

#===================================================================================================
class DbQueue(BaseQueue):
    '''One row per task and item in the table Fibs.Queue'''

    SCHEMA = """
create table if not exists Queue (
  Id       bigint unsigned not null auto_increment,
  Task     varchar(64)     not null,
  Item     varchar(2048)   not null,
  ItemHash binary(20)      not null,                    -- sha1 of the item (unique per task)
  State    enum('waiting','running','done','failed','dropped') not null default 'waiting',
  Engine   varchar(128)    default null,                -- <host>_<instance> while running
  Tries    int unsigned    not null default 0,
  Rc       int             default null,
  Added    datetime        not null default current_timestamp,
  Claimed  datetime        default null,
  Finished datetime        default null,
  primary key (Id),
  unique  key TaskItem (Task,ItemHash),
  key TaskState (Task,State,Added,Id),
  key TaskEngine (Task,Engine)
) engine=InnoDB default charset=utf8mb4"""

    CHUNK = 1000                                   # rows per insert statement

    def __init__(self,task,config):
        BaseQueue.__init__(self,task,config)
        self.backend = 'db'
        self.db = None
        self._connect()
        self._execute(self.SCHEMA)

    # -- connection handling: engines live for weeks, reconnect once if the server dropped us
    def _connect(self):
        self.db = MySQLdb.connect(read_default_file=MY_CNF,read_default_group="mysql",db="Fibs",
                                  charset='utf8mb4')
        self.db.autocommit(True)

    def _execute(self,sql,args=None,many=False):
        for attempt in (1,2):
            try:
                cursor = self.db.cursor()
                if many:
                    cursor.executemany(sql,args)
                else:
                    cursor.execute(sql,args)
                return cursor
            except MySQLdb.OperationalError as e:
                if attempt == 2 or e.args[0] not in (2006,2013,2055):   # gone away / lost
                    raise
                self._connect()

    @contextlib.contextmanager
    def transaction(self):
        try:
            self.db.ping()                         # a dropped connection is renewed before we start
        except MySQLdb.OperationalError:
            self._connect()
        self.db.autocommit(False)
        try:
            yield self.db.cursor()
            self.db.commit()
        except:
            self.db.rollback()
            raise
        finally:
            self.db.autocommit(True)

    def _hash(self,item):
        return hashlib.sha1(item.encode()).digest()

    def _upsert(self,cursor,items):
        # make the items waiting: new ones are inserted, finished/dropped ones become waiting again,
        # waiting and running ones are left alone
        sql = "insert into Queue (Task,Item,ItemHash) values (%s,%s,%s)" \
            + " on duplicate key update" \
            + "  Added  = if(State in ('done','failed','dropped'),current_timestamp,Added)," \
            + "  Engine = if(State in ('done','failed','dropped'),null,Engine)," \
            + "  State  = if(State in ('done','failed','dropped'),'waiting',State)"
        rows = [ (self.task,item,self._hash(item)) for item in items ]
        for i in range(0,len(rows),self.CHUNK):
            cursor.executemany(sql,rows[i:i+self.CHUNK])

    # -- views
    def waiting(self):
        c = self._execute("select Item from Queue where Task=%s and State='waiting'"
                          " order by Added,Id",(self.task,))
        return [ row[0] for row in c.fetchall() ]

    def count(self):
        c = self._execute("select count(*) from Queue where Task=%s and State='waiting'",(self.task,))
        return int(c.fetchone()[0])

    def running(self):
        # {engine id: (claimed at, [items])}
        c = self._execute("select Engine,unix_timestamp(Claimed),Item from Queue"
                          " where Task=%s and State='running' order by Engine,Claimed,Id",(self.task,))
        result = {}
        for (engine,claimed,item) in c.fetchall():
            if engine not in result:
                result[engine] = (float(claimed or 0),[])
            result[engine][1].append(item)
        return result

    def history(self,hours=24):
        # {state: number} of items finished in the last hours
        c = self._execute("select State,count(*) from Queue where Task=%s and State in"
                          " ('done','failed') and Finished > now() - interval %s hour group by State",
                          (self.task,int(hours)))
        return { state: int(n) for (state,n) in c.fetchall() }

    def failed(self):
        c = self._execute("select Item from Queue where Task=%s and State='failed' order by Finished",
                          (self.task,))
        return [ row[0] for row in c.fetchall() ]

    # -- changes by tools
    def add(self,items):
        # make the items waiting (unless already waiting or running), returns how many became waiting
        items = self._unique(items)
        before = self.count()
        with self.transaction() as cursor:
            self._upsert(cursor,items)
        self.snapshot(maxAge=0)
        return self.count() - before

    def replace(self,items):
        # the items become the complete waiting list (running ones stay running), returns length
        items = self._unique(items)
        with self.transaction() as cursor:
            cursor.execute("update Queue set State='dropped' where Task=%s and State='waiting'",
                           (self.task,))
            self._upsert(cursor,items)
        self.snapshot(maxAge=0)
        return self.count()

    def retryFailed(self):
        c = self._execute("update Queue set State='waiting',Engine=null,Added=current_timestamp"
                          " where Task=%s and State='failed'",(self.task,))
        self.snapshot(maxAge=0)
        return c.rowcount

    def purge(self,days):
        # forget finished and dropped items older than the given number of days
        c = self._execute("delete from Queue where Task=%s and State in ('done','failed','dropped')"
                          " and coalesce(Finished,Added) < now() - interval %s day",(self.task,int(days)))
        return c.rowcount

    def requeue(self,hours):
        # running items claimed more than hours ago (engine on a host that never came back)
        c = self._execute("update Queue set State='waiting',Engine=null where Task=%s and"
                          " State='running' and Claimed < now() - interval %s hour",(self.task,int(hours)))
        return c.rowcount

    # -- engine side
    def claim(self,engine,n):
        with self.transaction() as cursor:
            cursor.execute("select Id,Item from Queue where Task=%s and State='waiting'"
                           " order by Added,Id limit %s for update skip locked",(self.task,int(n)))
            rows = cursor.fetchall()
            if len(rows) > 0:
                ids = [ row[0] for row in rows ]
                cursor.execute("update Queue set State='running',Engine=%%s,Claimed=now(),Tries=Tries+1,"
                               "Rc=null,Finished=null where Id in (%s)"%(','.join(['%s']*len(ids))),
                               [engine] + ids)
        self.snapshot(maxAge=60)
        return [ row[1] for row in rows ]

    def done(self,engine,item,rc=0):
        self._execute("update Queue set State=%s,Rc=%s,Finished=now(),Engine=null"
                      " where Task=%s and ItemHash=%s and State='running' and Engine=%s",
                      ('done' if rc == 0 else 'failed',int(rc),self.task,self._hash(item),engine))

    def recover(self,engine):
        c = self._execute("select Item from Queue where Task=%s and State='running' and Engine=%s",
                          (self.task,engine))
        items = [ row[0] for row in c.fetchall() ]
        if len(items) > 0:
            self._execute("update Queue set State='waiting',Engine=null where Task=%s and"
                          " State='running' and Engine=%s",(self.task,engine))
        return items

    # -- read only views as files
    def snapshot(self,maxAge=60):
        # rewrite <base>.waiting and <base>.claimed unless they are younger than maxAge seconds
        waitingFile = self.base + '.waiting'
        try:
            if maxAge > 0 and time.time() - os.path.getmtime(waitingFile) < maxAge:
                return False
        except OSError:
            pass
        try:
            self._write(waitingFile,self.waiting())
            lines = []
            for engine,(t,items) in self.running().items():
                lines += [ '%s %s'%(engine,item) for item in items ]
            self._write(self.base + '.claimed',lines)
        except OSError as e:
            print(' WARNING -- could not write queue snapshot: %s'%(str(e)),file=sys.stderr)
            return False
        return True

    def importList(self):
        # move the items of the file backend (list file and what its engines had claimed, so stop
        # the engines first) into the database, the list file is kept as <list>.imported
        runningDir = self.base + '.running'
        claimed = []
        if os.path.isdir(runningDir):
            for name in sorted(os.listdir(runningDir)):
                if os.path.isfile(runningDir + '/' + name) and '.tmp-' not in name:
                    claimed += self._read(runningDir + '/' + name)
        items = claimed + self._read(self.listFile)
        n = self.add(items) if len(items) > 0 else 0
        if os.path.exists(self.listFile):
            os.rename(self.listFile,self.listFile + '.imported')
        if os.path.isdir(runningDir):
            for name in os.listdir(runningDir):
                os.unlink(runningDir + '/' + name)
            os.rmdir(runningDir)
        return n
