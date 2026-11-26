# FiBS - A Light Weight Fi(le) B(atch) S(ystem)

FiBS is a very simple batch system. A task is an executable that does something with one item (a
file name, an argument). The items wait in a work queue, and a number of engines on one or more
machines (workers) pull items from that queue and run the task on each of them. There is no central
scheduler: the engines synchronize through the queue (a list file under a database lock, or a
database table).

It is ideal for a large number of small, independent tasks that do not need many resources and can
run next to heavier work on busy machines: transferring, checking and cataloging files.

The main user is Kraken: the task `checkFile` checks and catalogs every file a Kraken job uploads to
the Tier-2 (see [Interface with Kraken](#interface-with-kraken)).

    item list --> work queue --> engines on the workers --> task <item> --> logs, exit code

## Prerequisites

- Python 3 with `mysqlclient` (`import MySQLdb`) on every worker.
- A MariaDB/MySQL database `Fibs` with the tables `Locks` (database lock) and, for the database
  queue, `Queue` (created on first use). The account needs SELECT, INSERT, UPDATE, DELETE (plus
  CREATE, INDEX, ALTER for creating `Queue`). The connection is read from `$HOME/.mysql/my.cnf`,
  group `[mysql]` (host, user, password, ssl). Ask the database administrator for help.
- systemd user instances on all workers, kept alive without a login (once per worker, as root):

        loginctl enable-linger <user>

- ssh to all workers without a password (`fibsService.py` reaches remote workers via ssh).
- The home directory may be shared (NFS) between the workers; FiBS is made for that.
- Only for the old service (`fibsService-pdsh.py`): `pdsh`. The current service does not need it.

## Installation

    git clone https://github.com/cpausmit/FiBS
    cd FiBS
    ./install.sh                  # generates setup.sh

`setup.sh` defines the environment. The installation here uses:

    FIBS_BASE=/home/tier3/cmsprod/Tools/FiBS          # the software
    FIBS_CFGS=$FIBS_BASE/config                       # task configurations <task>.cfg, <task>.bash
    FIBS_TASK=$FIBS_BASE/task                         # task executables
    FIBS_WORK=/home/tier3/cmsprod/cms/work/fibs       # the work queues (list files, views)
    FIBS_LOGS=/home/tier3/cmsprod/cms/logs/fibs       # engine and task logs

and adds `$FIBS_BASE/bin` to `PATH` and `$FIBS_BASE/python` to `PYTHONPATH`. Edit it if you want
other work or log areas, source it in your `.bashrc`, and make the directories:

    source $FIBS_BASE/setup.sh
    mkdir -p $FIBS_WORK $FIBS_LOGS

Engines started by systemd have no login shell. They source `bin/fibsEnv` instead, which sets up
Kraken (and with it FiBS, T2Tools, Dools) because `checkFile` needs all of them. Adapt `fibsEnv` if
FiBS is used without Kraken.

Finally install the systemd units (also done automatically by the first `fibsService.py start`):

    fibsService.py install

## Defining a task

A task `<task>` consists of

- `$FIBS_TASK/<script>`: the executable. It is called as `<script> <item>` (the item unquoted, so an
  item with spaces becomes several arguments). Exit code 0 means success.
- `$FIBS_CFGS/<task>.cfg`: how it runs.
- `$FIBS_CFGS/<task>.bash` (optional): sourced before the engine starts, e.g. `vomit.sh 1` to make
  sure there is a grid proxy.

The configuration, here of the test task `fake`:

    [general]
    task = fake.py          # executable in $FIBS_TASK
    list = fake.list        # name of the queue (the list file in $FIBS_WORK for the file backend)
    nentries = 2            # items an engine claims at a time
    #queue = db             # work queue backend: file (default) or db
    #debug = 2              # engine debug level

    [io]
    outerr = fake           # task logs go to $FIBS_LOGS/fake/

    [workers]
    list = submit00.mit.edu submit01.mit.edu
    nprocesses = 2          # engines per worker

Test the task by hand first:

    $FIBS_TASK/fake.py some-argument; echo $?

(`fake.py` prints a few lines, sleeps 16 s and exits with 21, so it shows up as failed.)

## Running a task

    fibsQueue fake add -  <<< $'argument-1\nargument-2\nargument-3\nargument-4'
    fibsService.py start  fake
    fibsService.py status fake
    fibsQueue      fake status
    fibsService.py stop   fake

The engines keep running when the queue is empty and pick up new items within 20 s, so a task
can stay started; stop it when it is no longer needed.

### What an engine does

    on start: put back the items this engine had claimed before (crash, kill, reboot)
    loop:     claim nentries items
              for each item: run  $FIBS_TASK/<script> <item>
                             stdout/stderr -> $FIBS_LOGS/<outerr>/<item basename>-<host>_<n>.out/.err
                             exit code != 0: both files moved to $FIBS_LOGS/<outerr>/errs/<rc>/
                             report the item as done (with its exit code)
              nothing claimed: sleep 20 s

The engine's own log is `$FIBS_LOGS/<outerr>-<host>_<n>.log` (start, every task command,
SUCCESS/ERROR per item). The engine id is `<host>_<n>`.

## Engines as systemd user units

Each engine is a systemd user unit `fibs@<task>:<host>:<n>.service` (unit files in `systemd/`,
installed to `~/.config/systemd/user`):

- systemd restarts an engine that dies after 60 s, without ever giving up, and starts the enabled
  engines at boot (needs linger, see Prerequisites).
- Stopping a unit stops the engine and the task it is running (whole cgroup, 30 s timeout).
- The home directory is shared, so all workers see all units. Each unit carries its host, and
  `fibsUnit --check` (ExecCondition) skips units of other hosts.
- `bin/fibsUnit` is what systemd runs: it sources `fibsEnv` and `<task>.bash`, sends all output to
  the engine log (the journal is not readable for the user), then runs `fibsEngine.py`.

`fibsService.py` manages the units of a task on all workers of `[workers] list` in parallel:

    fibsService.py install                 # (re)install the unit files and timers
    fibsService.py start   checkFile       # enable+start nprocesses engines per worker; engines above
                                           # nprocesses (number reduced) are stopped
    fibsService.py status  checkFile       # per worker: units by state, tasks running now
    fibsService.py restart checkFile       # needed to pick up changes of the engine or the units
    fibsService.py stop    checkFile       # stop and disable (no restart at boot)

`start` leaves running engines alone, so after changing `fibsEngine.py`, `fibsqueue.py` or a unit
use `restart`. Changes of the task script are picked up with the next item, no restart needed.

Timers (`systemctl --user list-timers 'fibs-*'`):

- `fibs-proxy.timer`: on each worker 5 min after boot and every 6 hours `vomit.sh 48` (renews the
  grid proxy when less than 48 hours are left). Log: `$FIBS_LOGS/proxy-<host>.log`.
- `fibs-purge@<host>.timer`: every Monday 06:00 `fibsQueue <task> purge 30` for each task with
  `queue = db`. Enabled by `fibsService.py install` on the host it is run on (one host is enough,
  currently t3desk000). Log: `$FIBS_LOGS/purge.log`. Run by hand:
  `systemctl --user start fibs-purge@<host>.service`.

Looking at a single engine by hand:

    systemctl --user status  fibs@checkFile:t3desk000:1.service
    systemctl --user restart fibs@checkFile:t3desk000:1.service
    tail -f $FIBS_LOGS/checkFile-t3desk000.mit.edu_1.log

In an x2go/remote desktop shell `DBUS_SESSION_BUS_ADDRESS` points to the desktop's bus and
`systemctl --user` fails ("Process org.freedesktop.systemd1 exited"). Set first:

    export XDG_RUNTIME_DIR=/run/user/$(id -u) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus

(`fibsService.py` does this itself.)

## The work queue: fibsQueue

All access to a queue goes through `fibsQueue` (command line) or `python/fibsqueue.py` (Python:
`fibsqueue.FibsQueue(task)`). Never edit the list file of a running task by hand.

    fibsQueue checkFile count              # waiting items                       (was: wc -l)
    fibsQueue checkFile ls                 # waiting items, one per line (pipe into grep, wc ...)
    fibsQueue checkFile ls --running       # items the engines are working on right now
    fibsQueue checkFile status             # waiting and running, per engine with age of its claim
    fibsQueue checkFile add     new.list   # add items (file, or stdin with - or no file)
    fibsQueue checkFile replace new.list   # the items become the complete waiting list

For both `add` and `replace`, items that are already waiting or running are left out, so the same
item is never worked on twice at the same time. Empty lines and lines starting with `#` are ignored.

### File backend (default)

- Waiting items are the lines of `$FIBS_WORK/<list>`, e.g. `checkFile.list` (look at it with
  `wc -l`, `grep`, `less`).
- Items an engine has claimed are in `$FIBS_WORK/<list base>.running/<host>_<n>`.
- Every change happens under the task's database lock (table `Fibs.Locks`, the lock `fibsLock.py`
  uses too) and is written atomically (temporary file + rename): readers never see a half list.
- `done` only removes the item from the running file; exit codes are in the logs only.

### Database backend (`queue = db`)

The queue is the table `Fibs.Queue`, one row per task and item:

    waiting --claim--> running --done--> done     (exit code 0)
                                     \-> failed   (exit code not 0, kept in Rc)
    waiting --replace (item not in the new list)--> dropped

- Engines claim with `SELECT ... FOR UPDATE SKIP LOCKED`: no lock, no waiting for each other.
- Adding an item that is done, failed or dropped makes it waiting again (that is how cataloging
  retries a file in the next cycle); `Tries` counts the claims.
- Lost connections to the database server are reconnected automatically.
- Read only views for looking at files, rewritten by the engines at most once a minute (so up to a
  minute old; `fibsQueue` is always current):

        $FIBS_WORK/<list base>.waiting     one waiting item per line
        $FIBS_WORK/<list base>.claimed     <engine> <item> per line

Additional commands:

    fibsQueue checkFile ls --failed        # items whose last try failed
    fibsQueue checkFile retry              # failed items become waiting again
    fibsQueue checkFile requeue 6          # running items claimed > 6 hours ago become waiting
                                           # (engine on a host that never came back)
    fibsQueue checkFile purge 30           # forget done/failed/dropped items older than 30 days
                                           # (weekly by fibs-purge@<host>.timer)
    fibsQueue checkFile import             # move the list file (and claimed items) into the table

Directly in the database, e.g.:

    select State,count(*) from Queue where Task='checkFile' group by State;
    select Engine,Item,Claimed from Queue where Task='checkFile' and State='running';

Switching a task to the database:

    fibsService.py stop checkFile
    # add  queue = db  to [general] in $FIBS_CFGS/checkFile.cfg
    fibsQueue checkFile import             # list kept as checkFile.list.imported
    fibsService.py start checkFile

and back to the file:

    fibsService.py stop checkFile
    ( fibsQueue checkFile ls; fibsQueue checkFile ls --running ) > $FIBS_WORK/checkFile.list
    # remove  queue = db  from $FIBS_CFGS/checkFile.cfg
    fibsService.py start checkFile

`checkFile` runs on the database backend (since 2026-11-25), all other tasks on the file backend.

## Interface with Kraken

Kraken jobs write their output to the Tier-2 into temporary directories. `checkFile` validates each
file and makes it part of the catalog. Kraken only talks to FiBS through `fibsQueue checkFile`,
so it does not care which backend is used.

### The life of an output file

1. The job uploads with `xrdcp` to `.../<dataset>/tmp_0_<...>/<uuid>_copy.root`, then tries to
   rename it to `<uuid>_tmp.root` (`saveOutputFile` in `Kraken/bin/commonKraken.sh`). The xrootd
   door does not allow the rename for the grid identity right now, so the file stays `_copy`.
2. The Kraken agent `catalogd` (system service, runs as cmsprod, every
   `KRAKEN_CATALOG_CYCLE_SECONDS`=300 s) looks at `fibsQueue checkFile count`. Only when nothing is
   waiting any more does it list all `*.root` files in the `$KRAKEN_TMP_PREFIX*` directories of the
   request sets in `$KRAKEN_REVIEW_CYCLE` and make them the new queue with
   `fibsQueue checkFile replace`. Files being checked right now are left out.
3. A `checkFile` engine claims the file and runs `task/checkFile.py <file>`:
   - `_copy.root`: younger than 30 min (modification time via `xrdfs stat`) -> SKIP, it might still
     be uploading; otherwise renamed to `_tmp.root` (`t2tools.py --action mv`) and processed.
   - `catalogFile.sh` reads the file and counts its events.
   - The expected number of events comes from the Kraken database (`Bambu`: Requests, Datasets,
     Lfns) for this request and LFN.
   - Counts agree and > 0: the file is moved to its final place (the `tmp_0_` directory level and
     `_tmp` in the name are dropped; if the final file already exists the new copy is removed) and
     a row is inserted into `Bambu.Files` (RequestId, FileName, NEvents, SizeBytes).
   - Counts disagree: the file stays. Only if it is corrupt (zombie, or no events readable) is it
     deleted, and never when it was modified less than 30 min ago (a partial upload looks corrupt).
4. Skipped and not yet valid files are still in the temporary directory at the next remake of the
   list and are checked again. `checkFile.py` exits 0 also for skipped or rejected files; a `failed`
   item in the queue means the script itself crashed (look in `$FIBS_LOGS/checkFile/errs/<rc>/`).

### Kraken tools using the queue

| Kraken                         | fibsQueue use                                                       |
|--------------------------------|---------------------------------------------------------------------|
| `agents/catalogd(-Template)`   | `count`; when 0: `replace tmp.list` (the full list of `tmp_` files)  |
| `bin/kickCatalog`              | lists all `tmp_*` files into `./checkFile.list`, then `replace`; `-q`: only `status` |
| `bin/recover.sh`, `recover.py` | `add checkFile.list` (files missing in the catalog), then `kickCatalog -q` |
| `bin/consistency.py`           | `add <file>.kraken-orphan` (files on disk not in the catalog), `status` |
| `bin/catalogMon.sh <book>`     | `ls \| grep <book> \| wc -l` (todo), `ls --running \| grep <book>` (now) |
| `bin/analyzeCatalog.py`        | no queue: reads `$FIBS_LOGS/checkFile/*.out` (run by `monitord`) for activity plots, ignores `SKIP -- file too young` runs |

`catalogd` is generated from `catalogd-Template` and installed to `/usr/local/Kraken/agents` by
the agents' `install.sh` (as root); after changing the template reinstall and restart `catalogd`.
The `checkFile.list` these tools write in their current directory is their own input file, not
the queue.

### Typical questions

    fibsQueue checkFile status                        # how much is left, what is running
    fibsQueue checkFile ls --running | grep <book>    # is my dataset being cataloged
    kickCatalog                                       # do not wait for catalogd: queue all tmp_ files now
    grep -l <uuid> $FIBS_LOGS/checkFile/*.out         # what happened to a file
    fibsQueue checkFile ls --failed                   # crashed checks; fibsQueue checkFile retry

## Trouble Shooting

- Nothing happens: `fibsService.py status <task>` (engines active?) and `fibsQueue <task> status`
  (anything waiting?). Then the engine log `$FIBS_LOGS/<task>-<host>_<n>.log`.
- An engine keeps restarting: the reason is at the end of its engine log (setup, database, proxy).
- `systemctl --user` fails in a desktop shell: see the bus address above.
- Grid proxy expired: `$FIBS_LOGS/proxy-<host>.log`, run `vomit.sh 48` by hand, check the timer.
- Items stuck as running on a host that is gone: `fibsQueue <task> requeue <hours>` (db), or
  `fibsQueue <task> add $FIBS_WORK/<base>.running/<host>_<n>` and remove that file (file backend).
- Database access: `$HOME/.mysql/my.cnf`, group `[mysql]`; test with
  `python3 -c "import fibsqueue; print(fibsqueue.FibsQueue('checkFile').count())"`.
- ssh to every worker has to work without a password.
- Too many task logs: `fibsCleanLogs <task>` keeps the newest 5000 in `$FIBS_LOGS/<task>/`.

## Sub directories

### ./bin

- `fibsService.py`: start/stop/status of the engines of a task (systemd user units).
- `fibsQueue`: look at and change the work queue of a task.
- `fibsEngine.py`: the engine (started by `fibsUnit`, not by hand).
- `fibsUnit`, `fibsEnv`: what the systemd units run, and the environment for them.
- `fibsLock.py`: hold the database lock of a task (`--cmd` runs a command inside the lock).
- `fibsCleanLogs`, `fibsLastLogs.py`, `fibsFindStuckEngines`: log cleanup and inspection.
- `analyze.py`, `plot_transfer_rate.py`, `showDownloadDuration.py`: activity plots for transfer tasks.
- Old engine management, replaced by `fibsService.py`: `fibsService-pdsh.py`, `fibsStart`,
  `fibsStop`, `fibsStatus`, `fibsStartEngine`, `fibs*RemoteOn`.

### ./config

Task configurations `<task>.cfg` and task setups `<task>.bash` (archive, checkFile, download, fake,
makeCatalog, tomittape, transfer*, updateFile, upload*, ...), plus worker lists `workers*.cfg`.

### ./python

- `fibsqueue.py`: the work queue (file and database backend).
- `dblock.py`: the database lock (table `Fibs.Locks`); `flock.py`: a file based lock.

### ./systemd

- `fibs@.service`: one engine.
- `fibs-proxy.service/.timer`: grid proxy renewal.
- `fibs-purge@.service/.timer`: weekly purge of the database queues.

### ./task

The task executables: `checkFile.py` (Kraken cataloging), `fake.py` (test), transfer, upload,
download, archive and others.
