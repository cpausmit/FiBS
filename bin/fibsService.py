#!/usr/bin/env python3
#---------------------------------------------------------------------------------------------------
# FiBS services: manage the engines of a task on all its workers as systemd user units.
#
#   fibsService.py install           install/refresh the unit files, enable the proxy renewal timer and
#                                    the weekly queue purge timer (on this host)
#   fibsService.py start   <task>    start (and enable at boot) [workers] nprocesses engines per worker
#   fibsService.py stop    <task>    stop (and disable) all engines of the task
#   fibsService.py restart <task>    stop, then start
#   fibsService.py status  <task>    engines per worker and what they are working on
#
# Each engine is the unit fibs@<task>:<host>:<n>.service (see $FIBS_BASE/systemd). Remote workers are
# reached via ssh (no password), the local host directly. Logs: $FIBS_LOGS/<task>-<host>_<n>.log
#---------------------------------------------------------------------------------------------------
import os,sys,re,glob,shutil,socket,subprocess,configparser
from concurrent.futures import ThreadPoolExecutor

UNIT_DIR = os.path.expanduser('~/.config/systemd/user')
UNITS = ['fibs@.service','fibs-proxy.service','fibs-proxy.timer','fibs-purge@.service','fibs-purge@.timer']
SSH = ['ssh','-x','-o','BatchMode=yes','-o','ConnectTimeout=20']
usage = " fibsService.py install | [start|stop|restart|status] <task>\n"

def short(host):
    return host.split('.')[0]

def isLocal(host):
    return short(host) == short(socket.gethostname())

# always talk to the systemd user manager's own bus (a desktop session, e.g. x2go, can point
# DBUS_SESSION_BUS_ADDRESS to its private bus where systemd is not reachable)
USER_BUS = 'export XDG_RUNTIME_DIR=/run/user/$(id -u) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus; '

def run(host,cmd):
    # run a shell command on the given host, return (rc,output)
    cmd = USER_BUS + cmd
    full = ['bash','-c',cmd] if isLocal(host) else SSH + [host,cmd]
    p = subprocess.run(full,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    return (p.returncode,p.stdout.strip())

def onAll(workers,makeCmd):
    # run a command on all workers in parallel and print the results in worker order
    with ThreadPoolExecutor(max_workers=max(1,len(workers))) as pool:
        results = list(pool.map(lambda w: (w,)+run(w,makeCmd(w)),workers))
    rc = 0
    for (worker,wrc,out) in results:
        for line in (out.split('\n') if out else []):
            print(" %-20s %s"%(short(worker),line))
        if wrc != 0:
            print(" %-20s ERROR (rc=%d)"%(short(worker),wrc))
            rc = 1
    return rc

def readConfig(task):
    configFile = os.environ.get('FIBS_CFGS','') + '/' + task + '.cfg'
    if not os.path.exists(configFile):
        print(f"\n ERROR: config file ({configFile}) does not exist.\n\n{usage}")
        sys.exit(1)
    config = configparser.RawConfigParser()
    config.read(configFile)
    workers = re.sub(' +',' ',config.get('workers','list')).strip().split(' ')
    nprocesses = 1
    if config.has_option('workers','nprocesses'):
        nprocesses = int(config.get('workers','nprocesses'))
    return (workers,nprocesses)

def instances(task,worker):
    # shell snippet listing the units of this task/worker that are loaded or enabled
    pattern = 'fibs@%s:%s:*.service'%(task,short(worker))
    return "{ systemctl --user list-units --all --plain --no-legend '%s' | awk '{print $1}';"%(pattern) \
        + " ls %s/default.target.wants/ 2>/dev/null | grep -F 'fibs@%s:%s:'; } | sort -u"\
        %(UNIT_DIR,task,short(worker))

def install():
    base = os.environ.get('FIBS_BASE','')
    os.makedirs(UNIT_DIR,exist_ok=True)
    for unit in UNITS:
        shutil.copy(base + '/systemd/' + unit,UNIT_DIR + '/' + unit)
        print(' installed: %s/%s'%(UNIT_DIR,unit))
    # the purge works on the database, so one host is enough: the one install is run on
    timer = 'fibs-purge@%s.timer'%(short(socket.gethostname()))
    rc = subprocess.call(USER_BUS + 'systemctl --user daemon-reload &&'
                         + ' systemctl --user enable --now -q %s'%(timer),shell=True)
    print(' enabled:   %s'%(timer) if rc == 0 else ' ERROR - could not enable %s'%(timer))
    return rc

def start(task,workers,nprocesses):
    def cmd(worker):
        h = short(worker)
        wanted = ' '.join('fibs@%s:%s:%d.service'%(task,h,i) for i in range(1,nprocesses+1))
        # stop instances beyond nprocesses (when the number was reduced), then start the wanted ones
        return "systemctl --user daemon-reload; systemctl --user enable --now fibs-proxy.timer -q;" \
            + " extra=$(%s | grep -vxF -e %s);"%(instances(task,worker),
                                                  ' -e '.join(wanted.split(' '))) \
            + " [ -n \"$extra\" ] && systemctl --user disable --now -q $extra;" \
            + " systemctl --user enable --now -q %s"%(wanted) \
            + " && echo \"started %d engine(s): fibs@%s:%s:1..%d\""%(nprocesses,task,h,nprocesses)
    return onAll(workers,cmd)

def stop(task,workers):
    def cmd(worker):
        return "units=$(%s); if [ -z \"$units\" ]; then echo 'no engines'; else"%(instances(task,worker)) \
            + " systemctl --user disable --now -q $units; echo \"stopped $(echo $units | wc -w) engine(s)\"; fi"
    return onAll(workers,cmd)

def status(task,workers):
    def cmd(worker):
        pattern = 'fibs@%s:%s:*.service'%(task,short(worker))
        return "systemctl --user list-units --all --plain --no-legend '%s'"%(pattern) \
            + " | awk '{n++; s[$3\"/\"$4]++} END {if(!n) print \"no engines\";" \
            + " else {printf \"%d engine(s):\",n; for(k in s) printf \" %s=%d\",k,s[k]; print \"\"}}';" \
            + " t=$(pgrep -u $USER -fc 'task/[%s]%s'); echo \"tasks running now: $t\""%(task[0],task[1:])
    return onAll(workers,cmd)

#===================================================================================================
#  M A I N
#===================================================================================================
if os.environ.get('FIBS_BASE','') == '':
    print('\n ERROR -- FiBS is not setup (FIBS_BASE not set). EXIT!\n')
    sys.exit(1)

if len(sys.argv) == 2 and sys.argv[1] == 'install':
    sys.exit(install())
if len(sys.argv) != 3:
    print("\n ERROR: input parameters.\n\n" + usage)
    sys.exit(1)

service = sys.argv[1]
task = sys.argv[2]
(workers,nprocesses) = readConfig(task)
print(' Task: %s  workers: %s  engines/worker: %d'%(task,' '.join(short(w) for w in workers),nprocesses))

if not os.path.exists(UNIT_DIR + '/fibs@.service'):
    install()

if   service == 'start':
    rc = start(task,workers,nprocesses)
elif service == 'stop':
    rc = stop(task,workers)
elif service == 'restart':
    rc = stop(task,workers)
    rc = start(task,workers,nprocesses) or rc
elif service == 'status':
    rc = status(task,workers)
else:
    print('\n ERROR - service command not known: %s\n\n%s'%(service,usage))
    rc = 1

sys.exit(rc)
