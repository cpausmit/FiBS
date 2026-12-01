#!/usr/bin/env python
#===================================================================================================
# This script checks a given file (argument) which is assumed to be located on the remote Tier-2
# storage and checks whether it is readable and has the number of events that are expected as
# derived from the input source. Files that are not compliant are deleted.
#
# Assuming now the file is complete. If the file is still located in a temporary directory it will
# be moved into its final location. If there is already a complete file in that location the new
# file will be deleted.
#
# The script relies on the catalogFile.sh script to be in its path. This script is responsible to
# perfrom the various tests on the file.
#===================================================================================================
import os,sys,socket,subprocess,re
import calendar,datetime,time
import MySQLdb
import rex

Prefix = os.getenv('KRAKEN_TMP_PREFIX')
CERT = '/tmp/x509up_u%d' % os.getuid()

# jobs upload to '<uuid>_copy.root' and rename to '<uuid>_tmp.root' when the copy is complete (if the
# storage lets them), files modified more recently than MIN_AGE seconds might still be uploading
XRD_DOOR = 't2dsk0011.cmsaf.mit.edu'
MIN_AGE = 30*60

usage = "\n   usage:  checkFile.py  <file> \n"

#===================================================================================================
#  H E L P E R S
#===================================================================================================
def isProxyValid():
    # extract the number of events in a given catalog entry
    cmd = 'voms-proxy-info -timeleft'
    p = subprocess.Popen(cmd.split(" "),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    (out, err) = p.communicate()
    rc = p.returncode

    nsec = 0
    lines = out.decode().split("\n")
    for line in lines:
        if line != '':
            nsec = int(line)

    return (nsec >= 10)

def showSetup(status):
    if   status == 'start':
        print("\n=-=-=-= Show who and where we are =-=-=-=\n")
        print(" Script:    %s"%(os.path.basename(__file__)))
        print(" Arguments: %s"%(" ".join(sys.argv[1:])))
        print(" ")
        print(" user executing: " + os.getenv('USER','unknown user'))
        print(" running on    : %s"%(socket.gethostname()))
        print(" running in    : %s"%(os.getcwd()))
        print(" start time    : %s"%(str(datetime.datetime.now())))
    elif status == 'end':
        print(" end   time    : %s"%(str(datetime.datetime.now())))
    else:
        print(" error time    : %s (%s)"%(str(datetime.datetime.now()),str(status)))
    print(" ")

    return

def catalogFile(file):
    # perfrom cataloging operation on one file (return the entry)

    cmd = 'catalogFile.sh ' + file
    list = cmd.split(" ")
    p = subprocess.Popen(list,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    (out, err) = p.communicate()
    rc = p.returncode

    entry = ''
    lines = out.decode().split("\n")
    for line in lines:
        if 'XX-CATALOG-XX 0000' in line:
            entry = line.replace('XX-CATALOG-XX 0000 ','')

    print('\n o-o-o OUT o-o-o \n%s\n\n o-o-o ERR (%d) o-o-o \n%s'%(out.decode(),rc,err.decode()))

    return (out.decode(),err.decode(),entry)

def findFileSize(file):

    fileSize = 0
    cmd = "t2tools.py --action ls --source " +  file
    print(' LIST: ' + cmd)
    (rc,out,err) = remoteX.executeLocalAction(cmd)
    fileSize = int((out.split(" ")[0]).split(":")[1])
    print(' size: %ld'%fileSize)

    return fileSize

def fileAge(file):
    # seconds since the last modification of the file (-1 if it cannot be determined)

    lfn = file.replace('/cms/store/','/store/',1)
    cmd = ['xrdfs',XRD_DOOR,'stat',lfn]
    try:
        p = subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        (out, err) = p.communicate(timeout=120)
    except Exception as e:
        print(' WARNING -- stat failed: %s'%(str(e)))
        return -1
    for line in out.decode().split("\n"):
        if line.startswith('MTime:'):
            mtime = calendar.timegm(time.strptime(line.split(':',1)[1].strip(),'%Y-%m-%d %H:%M:%S'))
            age = int(time.time()) - mtime
            print(' AGE: %d sec -- %s'%(age,file))
            return age
    print(' WARNING -- no modification time (rc=%d): %s'%(p.returncode,err.decode().strip()))
    return -1

def isYoung(file):
    # file was modified recently (or its age is unknown) so it might still be uploading

    age = fileAge(file)
    return (age < 0 or age < MIN_AGE)

def promoteCopy(file):
    # a '_copy' file that has not changed for long enough is complete: rename it to the '_tmp' name
    # (returns the new name, or '' if the file is to be left alone for now)

    if isYoung(file):
        print(' SKIP -- file too young, might still be uploading: %s'%(file))
        return ''
    tmpFile = file.replace('_copy.root','_tmp.root')
    cmd = "t2tools.py --action mv --source " +  file + " --target " + tmpFile
    print(' PROMOTE: ' + cmd)
    (rc,out,err) = remoteX.executeLocalAction(cmd)
    if rc != 0:
        print(' ERROR -- promote failed: %d\n  - out:\n %s\n  - err:\n %s'%(rc,out,err))
        return ''
    return tmpFile

def getName(file):
    # extract the unique file name

    f = file.split('/')
    fileName = (f.pop()).replace('.root','')
    fileName = fileName.replace('_tmp','')         # maybe this is a temporary file

    return fileName

def getFinalFile(file):
    # extract the unique file name

    finalFile = file

    if Prefix in file:
        f = file.split('/')
        tmp = f[-1].replace('_tmp','') 
        finalFile = "/".join(f[:-2])
        finalFile = finalFile + '/' + tmp
        
    return finalFile

def getFileInfo(file):
    # extract the unique request id this file is part of

    requestId = -1
    datasetId = -1
    blockName = ""
    nEventsLfn = -1
    blockName = ""

    f = file.split('/')

    # make sure we have a good file name
    if len(f) < 6:
        return (requestId, datasetId)
        

    if Prefix in file:
        dataset = f[-3]
        version = f[-4]
        mitcfg = f[-5]
    else:
        dataset = f[-2]
        version = f[-3]
        mitcfg = f[-4]

    # decode the dataset
    f = dataset.split('+')
    if len(f) < 3:
        print(" ERROR - dataset name not correctly formed: " + dataset)
        sys.exit(0)
    process = f[0]
    setup = f[1]
    tier = f[2]

    sql = "select RequestId, Datasets.DatasetId, BlockName, Lfns.NEvents from Requests" \
        + " inner join Datasets on Datasets.DatasetId = Requests.DatasetId" \
        + " inner join Blocks on Blocks.DatasetId = Datasets.DataSetId" \
        + " inner join Lfns on Lfns.BlockId = Blocks.BlockId" \
        + " where " \
        + " DatasetProcess = '%s' and DatasetSetup='%s' and DatasetTier='%s'"%(process,setup,tier) \
        + " and RequestConfig = '%s' and RequestVersion = '%s'"%(mitcfg,version) \
        + " and Lfns.FileName = '%s' "%(getName(file))

    print(' SQL - ' + sql)

    try:
        # Execute the SQL command
        Cursor.execute(sql)
        results = Cursor.fetchall()
    except:
        print('ERROR(%s) - could not find request id.'%(sql))

    # found the request Id
    for row in results:
        requestId = int(row[0])
        datasetId = int(row[1])
        blockName = row[2]
        nEventsLfn = int(row[3])

        print(row)
        
    return (requestId, datasetId, blockName, nEventsLfn, mitcfg, version, dataset)

def numberOfEventsInEntry(entry):
    # extract the number of events in a given catalog entry

    f = entry.split(" ")
    nEvents = -1
    if len(f)>2: 
        nEvents = int(f[2])

    return nEvents

def jobReportBases():
    # the job reports (<GPACK>.empty) are returned by condor to <home>/cms/data/... of the submitting
    # account: cmsprod and the remote submit user (KRAKEN_REMOTE_USER), KRAKEN_JOB_REPORT_BASES overrides
    bases = os.getenv('KRAKEN_JOB_REPORT_BASES','')
    if bases != '':
        return bases.split(':')
    bases = [os.path.expanduser('~')]
    user = os.getenv('KRAKEN_REMOTE_USER','')
    if user != '':
        home = os.path.expanduser('~' + user)
        if home != '~' + user and home not in bases:
            bases.append(home)
    return bases

def droppedEventsOk(config,version,dataset,fileName,nEventsLfn,nEvents):
    # a job running with TryToContinue skips events that throw, the output is then short; accept it
    # only if the job report shows all input events read, no framework error and exactly the number
    # of events written that we found in the file (anything else, like a truncated file, is rejected)

    for base in jobReportBases():
        report = "%s/cms/data/%s/%s/%s/%s.empty"%(base,config,version,dataset,fileName)
        try:
            with open(report) as fileH:
                text = fileH.read()
        except (IOError,OSError):
            continue
        print(' REPORT: ' + report)

        error = re.search(r'<FrameworkError\s+ExitStatus="(\d+)"',text)
        if error and int(error.group(1)) != 0:
            print(' REPORT: framework error %s'%(error.group(1)))
            continue
        nRead = sum(int(n) for n in re.findall(r'<EventsRead>\s*(\d+)\s*</EventsRead>',text))
        written = re.findall(r'<TotalEvents>\s*(\d+)\s*</TotalEvents>',text)
        nWritten = int(written[0]) if len(written) == 1 else -1
        print(' REPORT: read %d (lfn %d), written %d (file %d)'%(nRead,nEventsLfn,nWritten,nEvents))
        if nRead == nEventsLfn and nWritten == nEvents:
            return True

    return False

def makeDatabaseEntry(requestId,fileName,nEvents,fileSize):

    sql = "insert into Files(RequestId,FileName,NEvents,SizeBytes) " \
        + " values(%d,'%s',%d,%ld)"%(requestId,fileName,nEvents,fileSize)
    print(' SQL: ' + sql)
    try:
        # Execute the SQL command
        Cursor.execute(sql)
    except MySQLdb.IntegrityError as e:
        if e.args[0] == 1062:
            print(" WARNING -- entry was already in table.")
        else:
            print('ERROR(%s) - could not insert new file.'%(sql))
            raise

def processFile(file):
    # a job's upload under the '_copy' name is only processed once it is complete
    if file.endswith('_copy.root'):
        file = promoteCopy(file)
        if file == '':
            showSetup('end')
            return

    # doing the cataloging here: result is the number of events found in the file
    (out,err,entry) = catalogFile(file)
    nEvents = numberOfEventsInEntry(entry)
    
    delete = False
    if "Object is in 'zombie' state" in out or nEvents == -1:
        delete = True
        print('\n o=o=o=o File corrupt, schedule deletion. o=o=o=o \n')
    
    print(' CATALOG: %d -- %s'%(nEvents,file))
    
    # find all relevant information about the file
    fileName = getName(file)
    (requestId,datasetId,blockName,nEventsLfn,config,version,dataset) = getFileInfo(file)
    
    print(' Compare: %d [lfn] and %d [output]'%(nEventsLfn,nEvents))
        
    accept = (nEvents == nEventsLfn and nEvents>0)
    if not accept and not delete and 0 < nEvents < nEventsLfn:
        accept = droppedEventsOk(config,version,dataset,fileName,nEventsLfn,nEvents)
        if accept:
            print(' ACCEPT -- job skipped %d bad events (TryToContinue), report confirms the output'%\
                  (nEventsLfn-nEvents))

    if accept:
        # now move file to final location
        finalFile = getFinalFile(file)
        fileSize = findFileSize(file)
    
        if Prefix in file:
            cmd = "t2tools.py --action mv --source " +  file + " --target " + finalFile
            print(' MOVE: ' + cmd)
            (rc,out,err) = remoteX.executeLocalAction(cmd)
            if rc != 0:
                print(' ERROR -- move failed: %d\n  - out:\n %s\n  - err:\n %s'%(rc,out,err))
                if ': File exists' in out:
                    print(' REASON -- file exists: %s'%(finalFile))
                    cmd = "t2tools.py --action rm --source " +  file
                    print(' REMOVE: ' + cmd)
                    (rc,out,err) = remoteX.executeLocalAction(cmd)
                    
        
        # add a new catalog entry
        makeDatabaseEntry(requestId,fileName,nEvents,fileSize)
        showSetup('end')
    
    else:
        print(' ERROR: event counts disagree or not positive (LFN %d,File %d). EXIT!'%\
              (nEventsLfn,nEvents))
    
        if delete and isYoung(file):
            # might be a partial upload: do not delete now, it is checked again in a later cycle
            delete = False
            print(' SKIP -- file too young, not deleted (might still be uploading): %s'%(file))
        if delete:
            cmd = "t2tools.py --action rm --source " +  file
            #print(' REMOVING FILE: ' + cmd,file=sys.stderr)
            print(' REMOVING FILE: ' + cmd)
            (rc,out,err) = remoteX.executeLocalAction(cmd)
        showSetup(-1)
        showSetup('end')

    return
    
#===================================================================================================
#  M A I N
#===================================================================================================
# make sure command line is complete
if len(sys.argv) < 1:
    print(" ERROR -- " + usage)
    sys.exit(1)

if not isProxyValid():
    print(" ERROR -- no valid proxy !!")
    sys.exit(1)
    
# make announcement
showSetup('start')
    
# command line variables
files = sys.argv[1:]

# Make sure database is there
Db = MySQLdb.connect(read_default_file="/home/tier3/cmsprod/.mysql/my.cnf",read_default_group="mysql",db="Bambu")
Cursor = Db.cursor()
# make sure we can work remotely
remoteX = rex.Rex('none','none')

for file in files:
    print(" INFO - checkFile.py %s"%(file))
    processFile(file)
