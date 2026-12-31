#!/usr/bin/env python3
"""Reviewed root-only Core account migration; never uses Docker for privilege."""
from __future__ import annotations

import argparse
import ast
import fcntl
import grp
import io
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time

PROJECT=Path('/home/example/rio-nas-pc-integration-20261012')
OPERATOR='example'
CORE='rio-core'
ROOT_STATE=Path('/var/lib/rio-core-install')
POLICY=Path('/etc/rio-execution/peers.json')
CORE_UNIT='rio-execution-isolated.service'
BRIDGE_UNIT='rio-execution-bridge.service'
CORE_SOCKET='/run/rio-execution-core/service.sock'
BRIDGE_SOCKET='/run/rio-execution-bridge/service.sock'
SYSTEM_UNITS=Path('/etc/systemd/system')
BACKUPS=Path('/var/backups/rio-core')


def run(args,**kwargs):
    kwargs.setdefault('check',True);kwargs.setdefault('capture_output',True)
    return subprocess.run(args,**kwargs)


def as_operator(args,**kwargs):
    user=pwd.getpwnam(OPERATOR)
    environment=['HOME='+user.pw_dir,'USER='+OPERATOR,'LOGNAME='+OPERATOR,
        'PATH=/usr/bin:/bin','XDG_RUNTIME_DIR=/run/user/'+str(user.pw_uid),
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/'+str(user.pw_uid)+'/bus']
    return run(['/usr/sbin/runuser','-u',OPERATOR,'--','/usr/bin/env','-i',*environment,'LANG=C.UTF-8','TZ=Asia/Seoul',*args],**kwargs)


def user_unit(*args,**kwargs):
    return as_operator(['/usr/bin/systemctl','--user',*args],**kwargs)


def system_unit(*args,**kwargs):return run(['/usr/bin/systemctl',*args],**kwargs)


def root_directory(path,mode=0o755):
    path=Path(path)
    if path.exists():
        info=path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:
            raise ValueError('UNSAFE_ROOT_DIRECTORY')
    else:path.mkdir(mode=mode)
    return path


def root_file(path,data,mode=0o644):
    path=Path(path)
    if path.is_symlink():raise ValueError('SYMLINK_INSTALL_TARGET')
    if path.exists() and (path.stat().st_uid!=0 or path.stat().st_mode&0o022):raise ValueError('UNSAFE_INSTALL_TARGET')
    fd,name=tempfile.mkstemp(prefix='.rio-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.chmod(name,mode);os.replace(name,path)
    finally:Path(name).unlink(missing_ok=True)


def read_root_file(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        meta=os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid!=0 or meta.st_mode&0o022 or meta.st_size>1048576:
            raise ValueError('ROOT_OWNED_INSTALL_RECORD_REQUIRED')
        return stream.read()


def snapshot_database(source,target,uid,gid):
    source=Path(source);target=Path(target)
    info=source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077:raise ValueError('PRIVATE_DATABASE_REQUIRED')
    if target.is_symlink():raise ValueError('DATABASE_SYMLINK')
    src=sqlite3.connect('file:'+str(source)+'?mode=ro',uri=True);dst=sqlite3.connect(target)
    try:src.backup(dst)
    finally:dst.close();src.close()
    os.chmod(target,0o600);os.chown(target,uid,gid)
    # SQLite can create WAL sidecars during a privileged offline snapshot.
    # Leave each database usable by its actual account, without following links.
    for database,owner,group in ((source,info.st_uid,info.st_gid),(target,uid,gid)):
        for suffix in ('-wal','-shm'):
            side=Path(str(database)+suffix)
            try:fd=os.open(side,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            except FileNotFoundError:continue
            try:
                meta=os.fstat(fd)
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1:raise ValueError('UNSAFE_DATABASE_SIDECAR')
                if meta.st_uid==0:
                    os.fchown(fd,owner,group);os.fchmod(fd,0o600)
            finally:os.close(fd)


def operator_python(code,*,release=PROJECT,data=None):
    return as_operator(['/usr/bin/env','PYTHONPATH='+str(release),'/usr/bin/python3','-c',code],input=data,cwd=release)


class DeploymentProbeError(ValueError):
    def __init__(self, diagnostic):
        self.diagnostic=diagnostic
        super().__init__(diagnostic['check']+'_FAILED: '+diagnostic['stage']+' / '+diagnostic['code'])


def operator_probe(check,code,*,release,backup=None):
    """Keep private subprocess evidence; expose only bounded diagnostic codes."""
    try:return json.loads(operator_python(code,release=release).stdout)
    except subprocess.CalledProcessError as error:
        diagnostic={'check':check,'stage':'UNKNOWN','code':'SUBPROCESS_FAILED','returncode':error.returncode}
        stderr=error.stderr or b'';stdout=error.stdout or b''
        if isinstance(stderr,str):stderr=stderr.encode()
        if isinstance(stdout,str):stdout=stdout.encode()
        for line in stderr.decode(errors='replace').splitlines():
            if not line.startswith('RIO_DEPLOY_PROBE '):continue
            try:row=json.loads(line.removeprefix('RIO_DEPLOY_PROBE '))
            except ValueError:continue
            if not isinstance(row,dict):continue
            for key in ('stage','code','state'):
                value=row.get(key)
                if isinstance(value,str) and re.fullmatch('[A-Z_]{1,80}',value):diagnostic[key]=value
        if backup is None:
            backup=ROOT_STATE/('probe-'+str(time.time_ns()));backup.mkdir(mode=0o700)
        root_file(backup/(check.lower()+'-stdout.txt'),stdout,0o600)
        root_file(backup/(check.lower()+'-stderr.txt'),stderr,0o600)
        diagnostic['evidence_directory']=str(backup)
        raise DeploymentProbeError(diagnostic) from None


def inspect_core_account(core,release):
    inspected=run(['/usr/sbin/runuser','-u',CORE,'--','/usr/bin/env','-i','HOME='+core.pw_dir,'USER='+CORE,
                   'PATH=/usr/bin:/bin','PYTHONDONTWRITEBYTECODE=1','/usr/bin/python3','-s','-m','core.execution.isolation_audit'],cwd=release)
    value=json.loads(inspected.stdout)
    if value.get('uid')!=core.pw_uid or value.get('docker_file_access') is not False or value.get('docker_connect')!='DENIED':
        raise ValueError('ACCOUNT_DOCKER_DENIAL_NOT_PROVEN')
    return value


def check_approval_queue(db):
    """Never strand an unexpired review or silently change a remembered choice."""
    tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'themis_intents','themis_rules'} <= tables:
        raise ValueError('THEMIS_LEDGER_REQUIRED')
    if db.execute("SELECT 1 FROM themis_intents WHERE state='PENDING' AND expires>? LIMIT 1",
                  (time.time(),)).fetchone():
        raise ValueError('WAIT_FOR_THEMIS_REVIEW')
    for table in ('themis_rules','themis_denials'):
        if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE revoked IS NULL LIMIT 1').fetchone():
            raise ValueError('REVIEW_REMEMBERED_CHOICES_FIRST')


def check_switch_snapshots(core_db,bridge_db):
    """Check both stopped ledgers again, including on interrupted activation."""
    for path in (core_db,bridge_db):
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
        try:
            if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
                raise ValueError('INVALID_UPGRADE_SNAPSHOT')
            if db.execute("SELECT 1 FROM calls WHERE state='IN_FLIGHT' LIMIT 1").fetchone():
                raise ValueError('WAIT_FOR_DISPATCH')
            if path==bridge_db:check_approval_queue(db)
            elif db.execute("SELECT 1 FROM tasks WHERE state IN ('QUEUED','RUNNING') LIMIT 1").fetchone():
                raise ValueError('WAIT_FOR_ACTIVE_TASKS')
        finally:db.close()


def idle_check():
    op=pwd.getpwnam(OPERATOR)
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():continue
        try:
            if path.stat().st_uid!=op.pw_uid:continue
            args=(path/'cmdline').read_bytes().split(b'\0')
            if ((b'--core' in args and any(a==b'main.py' or a.endswith(b'/main.py') for a in args))
                    or ((b'console' in args or b'gui' in args) and any(a.endswith(b'/rio-themis.py') for a in args))):
                raise ValueError('CLOSE_CORE_CLIENT_FIRST')
        except (FileNotFoundError,PermissionError):continue
    marker=ROOT_STATE/'current.json'
    record=json.loads(marker.read_text()) if marker.exists() else {}
    isolated=record.get('status') in {'ISOLATED_CORE_ACTIVE','UPGRADE_RECOVERY_REQUIRED'}
    path=Path('/var/lib/rio-core/core.sqlite3') if isolated else Path(op.pw_dir)/'.local/state/rio/core/core.sqlite3'
    db=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True)
    try:
        if db.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('QUEUED','RUNNING')").fetchone()[0]:raise ValueError('WAIT_FOR_ACTIVE_TASKS')
        if db.execute("SELECT COUNT(*) FROM calls WHERE state='IN_FLIGHT'").fetchone()[0]:raise ValueError('WAIT_FOR_DISPATCH')
    finally:db.close()
    bridge=Path(op.pw_dir)/'.local/state/rio/execution-bridge/core.sqlite3'
    guarded=record.get('themis_required') and record.get('status')=='ISOLATED_CORE_ACTIVE'
    if guarded and not bridge.is_file():raise ValueError('THEMIS_LEDGER_REQUIRED')
    if isolated and bridge.exists():
        db=sqlite3.connect('file:'+str(bridge)+'?mode=ro',uri=True)
        try:
            if db.execute("SELECT COUNT(*) FROM calls WHERE state='IN_FLIGHT'").fetchone()[0]:raise ValueError('WAIT_FOR_BRIDGE_DISPATCH')
            if guarded:check_approval_queue(db)
        finally:db.close()


PRODUCT_VERSION_SOURCE = 'core/product_version.py'


def archived_product_version(source):
    # Read the reviewed archive literal; never import archived code as root.
    try:
        tree = ast.parse(source, filename=PRODUCT_VERSION_SOURCE)
    except (SyntaxError, ValueError):
        raise ValueError('PRODUCT_VERSION_LITERAL_REQUIRED') from None
    statements = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
    if len(statements) == 1 and isinstance(node := statements[0], ast.Assign):
        if (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'PRODUCT_VERSION' and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str) and re.fullmatch(r'v[0-9]+\.[0-9]+(?:\.[0-9]+)?', node.value.value)):
            return node.value.value
    raise ValueError('PRODUCT_VERSION_LITERAL_REQUIRED')


def source_release(commit, source_project=None):
    source = PROJECT if source_project is None else Path(source_project).resolve()
    if source_project is not None:
        # Alternate checkout must belong to this same repository; policy and
        # operator configuration still refer to the original PROJECT.
        def common(path):
            raw=as_operator(['/usr/bin/git','-C',str(path),'rev-parse','--path-format=absolute','--git-common-dir']).stdout.decode().strip()
            return Path(raw).resolve()
        if not source.is_absolute() or common(source)!=common(PROJECT):
            raise ValueError('SOURCE_MUST_BE_SAME_REPOSITORY_WORKTREE')
    if not re.fullmatch('[0-9a-f]{40}',commit):raise ValueError('FULL_REVIEWED_COMMIT_REQUIRED')
    head=as_operator(['/usr/bin/git','-C',str(source),'rev-parse','HEAD']).stdout.decode().strip()
    if head!=commit:raise ValueError('REVIEWED_COMMIT_CHANGED')
    files=as_operator(['/usr/bin/git','-C',str(source),'ls-tree','-r','--name-only',commit]).stdout.decode().splitlines()
    reference_files={
        'schema.sql','receipt-v1.schema.json',
        'rust/work-contract/Cargo.toml','rust/work-contract/Cargo.lock',
        'rust/work-contract/src/lib.rs','rust/work-contract/src/main.rs',
        'config/identity.yaml','config/identity.nas.yaml',
        'tools/rio-runtime/nas/rio-themis.py','tools/rio-runtime/nas/rio-core-accounts.py',
    }
    files=[p for p in files if (p.startswith('core/') and p.endswith('.py')) or ('/' not in p and p.endswith('.py')) or p in reference_files]
    changed=as_operator(['/usr/bin/git','-C',str(source),'diff','--name-only',commit,'--',*files]).stdout
    if changed.strip():raise ValueError('REVIEWED_CORE_SOURCE_CHANGED')
    data=as_operator(['/usr/bin/git','-C',str(source),'archive','--format=tar',commit,'--',*files]).stdout
    if len(data)>32*1024*1024:raise ValueError('SOURCE_LIMIT')
    marker={'commit':commit,'files':len(files)}
    if PRODUCT_VERSION_SOURCE in files:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            member=archive.getmember(PRODUCT_VERSION_SOURCE)
            if not member.isfile() or not 0 < member.size <= 4096:
                raise ValueError('PRODUCT_VERSION_LITERAL_REQUIRED')
            marker['product_version']=archived_product_version(archive.extractfile(member).read())
    parent=root_directory('/opt/rio-core');releases=root_directory(parent/'releases')
    target=releases/commit
    if target.exists():raise ValueError('RELEASE_ALREADY_EXISTS')
    target.mkdir(mode=0o755)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            parts=Path(member.name).parts
            if member.name.startswith('/') or '..' in parts or not (member.isfile() or member.isdir()):raise ValueError('UNSAFE_ARCHIVE_MEMBER')
            destination=target/member.name
            if member.isdir():destination.mkdir(parents=True,exist_ok=True,mode=0o755)
            else:
                destination.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
                destination.write_bytes(archive.extractfile(member).read());destination.chmod(0o644)
    root_file(target/'RELEASE.json',json.dumps(marker).encode())
    return target


def units(release,op,core,*,themis=False):
    bridge=f'''[Unit]
Description=Rio operator adapters and model bridge (no generic shell/Builder RPC)
After=network.target
[Service]
Type=exec
User={OPERATOR}
Group={op.pw_gid}
WorkingDirectory={release}
Environment=HOME={op.pw_dir}
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=RIO_TOOLS_SOCKET={op.pw_dir}/.local/state/rio/tools-llm-20261014/service.sock
Environment=XDG_RUNTIME_DIR=/run/user/{op.pw_uid}
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{op.pw_uid}/bus
ExecStart=/usr/bin/python3 -m core.execution.bridge
RuntimeDirectory=rio-execution-bridge
RuntimeDirectoryMode=0711
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateTmp=yes
ProtectSystem=full
ReadOnlyPaths=/opt/rio-core
Restart=on-failure
RestartSec=5
TimeoutStopSec=10
[Install]
WantedBy=multi-user.target
'''
    isolated=f'''[Unit]
Description=Rio execution Core in a separate account without Docker access
Requires={BRIDGE_UNIT}
After={BRIDGE_UNIT}
[Service]
Type=exec
User={CORE}
Group={core.pw_gid}
WorkingDirectory={release}
Environment=HOME={core.pw_dir}
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONNOUSERSITE=1
ExecStart=/usr/bin/python3 -s -m core.execution.isolated
RuntimeDirectory=rio-execution-core
RuntimeDirectoryMode=0711
StateDirectory=rio-core
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths={core.pw_dir} /run/rio-execution-core
InaccessiblePaths=-/var/run/docker.sock -/run/docker.sock -/run/containerd -/run/user/{op.pw_uid}
RestrictAddressFamilies=AF_UNIX
RestrictSUIDSGID=yes
LockPersonality=yes
Restart=on-failure
RestartSec=5
TimeoutStopSec=10
[Install]
WantedBy=multi-user.target
'''
    if themis:
        bridge=bridge.replace('ExecStart=/usr/bin/python3 -m core.execution.bridge',
            'ExecStart=/usr/bin/python3 '+str(release/'tools/rio-runtime/nas/rio-themis.py')+' bridge')
    return {BRIDGE_UNIT:bridge,CORE_UNIT:isolated}


ACTIVE_CONTEXT=r'''
import json,re,sys
from core.execution.client import CoreClient
from core.execution.types import source_revision

try:
 h=CoreClient('/run/rio-execution-core/service.sock').request('health')
 if (h.get('ready') is not True or h.get('source_revision')!=source_revision()
     or h.get('docker_socket_access') is not False):
  raise ValueError('ACTIVE_CORE_HEALTH_MISMATCH')
 audit=h['isolation_audit']
 ctx=audit['operator_context']
 def digest(x):
  return isinstance(x,str) and re.fullmatch('[a-f0-9]{64}',x) is not None
 if (audit.get('docker_connect')!='DENIED' or not isinstance(ctx,dict)
     or set(ctx)!={'identity','model','memory'} or not digest(ctx['model'])
     or not digest(ctx['memory']) or (ctx['identity'] is not None and not digest(ctx['identity']))):
  raise ValueError('ACTIVE_CORE_CONTEXT_INVALID')
 print(json.dumps({'process_uid':h['process_uid'],'operator_context':ctx}))
except Exception as exc:
 code=str(exc)
 if code not in {'ACTIVE_CORE_HEALTH_MISMATCH','ACTIVE_CORE_CONTEXT_INVALID'}:
  code='ACTIVE_CORE_CONTEXT_UNAVAILABLE'
 print('RIO_DEPLOY_PROBE '+json.dumps({'stage':'ACTIVE_CORE_HEALTH','code':code}),file=sys.stderr)
 raise
'''

REGISTRY_PREFLIGHT=r'''
import json,os,sys
from pathlib import Path
from core.execution.adapters import registry_request
from core.execution.catalog import approved_generated
from core.execution.client import CoreClient
stage='REGISTRY_SOCKET'
try:
 os.environ['RIO_TOOLS_SOCKET']=str(Path.home()/'.local/state/rio/tools-llm-20261014/service.sock')
 caps=registry_request('capabilities')
 if caps.get('expected_hash') is not True:raise ValueError('REGISTRY_HASH_PINNING_REQUIRED')
 stage='REGISTRY_APPROVED_SRT'
 item=registry_request('describe',name='srt_inspect')
 if not approved_generated(item):raise ValueError('APPROVED_SRT_REQUIRED')
 if item['hash']!='dc42b1830aec8838a7e111e7219c1b223b835a14d4ff728a3541cdce0d0a8e15':raise ValueError('SRT_PACKAGE_CHANGED')
 if item['contract'].get('image_id')!='sha256:55054f75a10b9d3cb7ab56a4fd38ddcbb3f72361eaea6414a8fe33db8dabdc08':raise ValueError('SRT_IMAGE_CHANGED')
 stage='CORE_REGISTRY_CATALOG'
 descriptor=CoreClient('/run/rio-execution-core/service.sock').request('catalog.describe',name='registered.srt_inspect')
 if not descriptor or descriptor.get('package_hash')!=item['hash']:raise ValueError('CORE_SRT_CATALOG_UNAVAILABLE')
 print(json.dumps({'approved_srt_ready':True,'package_hash':item['hash'],'image_id':item['contract']['image_id']}))
except Exception as error:
 code=str(error) if isinstance(error,ValueError) and str(error).isupper() and str(error).replace('_','').isalpha() else 'REGISTRY_UNAVAILABLE' if isinstance(error,OSError) else 'PREFLIGHT_FAILED'
 print('RIO_DEPLOY_PROBE '+json.dumps({'stage':stage,'code':code}),file=sys.stderr,flush=True)
 raise
'''


SMOKE=r'''
from core.execution.client import CoreClient
from core.execution.types import source_revision
import json,time,sys

def stage(name,**details):
 print('RIO_DEPLOY_PROBE '+json.dumps({'stage':name,**details}),file=sys.stderr,flush=True)
stage('HEALTH')
c=CoreClient('/run/rio-execution-core/service.sock')
end=time.monotonic()+25
while True:
 try:
  h=c.request('health')
  if h['ready']:break
 except (OSError,ValueError):
  if time.monotonic()>end:raise
 if time.monotonic()>end:raise RuntimeError('CORE_NOT_READY')
 time.sleep(.2)
stage('ACCOUNT_BOUNDARY')
assert not h['docker_socket_access'] and h['isolation_audit']['docker_connect']!='ALLOWED'
assert h['source_revision']==source_revision()
stage('SRT_CATALOG')
descriptor=c.request('catalog.describe',name='registered.srt_inspect')
assert descriptor and descriptor.get('package_hash')=='dc42b1830aec8838a7e111e7219c1b223b835a14d4ff728a3541cdce0d0a8e15'
s=c.request('session.open')['session']
out={'health':h,'tasks':[]}
for label,request in (('CORE_STATUS','/core status'),('SRT_EXECUTION','/tools call srt_inspect '+json.dumps({'text':'1\n00:00:00,000 --> 00:00:01,000\nHello Rio\n'}))):
 stage(label)
 t=c.request('task.submit',session=s,request=request);deadline=time.monotonic()+35
 while True:
  value=c.request('task.status',session=s,id=t['id'])
  if value['state'] not in ('QUEUED','RUNNING'):break
  if time.monotonic()>deadline:raise RuntimeError('SMOKE_TASK_TIMEOUT')
  time.sleep(.2)
 stage(label,state=value['state'])
 if value['state']!='COMPLETED':
  events=c.request('task.events',session=s,after=0)
  for event in events:
   if event.get('task_id')==t['id'] and event.get('kind')=='EXECUTION_BLOCKED':stage(label,state=value['state'],code=event['payload'].get('code','EXECUTION_BLOCKED'))
  raise RuntimeError('SMOKE_TASK_NOT_COMPLETED')
 out['tasks'].append({'id':t['id'],'state':value['state']})
stage('SRT_EVIDENCE')
events=c.request('task.events',session=s,after=0)
for e in events:
 if e['kind']=='TOOL_RESULT' and e['payload']['name']=='registered.srt_inspect':
  r=e['payload']['result'];assert r['confirmation']=='VALIDATED_OUTPUT'
  assert r['evidence']['package_hash']=='dc42b1830aec8838a7e111e7219c1b223b835a14d4ff728a3541cdce0d0a8e15'
  assert r['evidence']['output']['image_id']=='sha256:55054f75a10b9d3cb7ab56a4fd38ddcbb3f72361eaea6414a8fe33db8dabdc08'
  assert r['evidence']['output']['result']=={'segments':1,'valid_segments':1,'total_duration_ms':1000,'timeline_duration_ms':1000,'invalid_times':[],'overlap_count':0}
  out['srt']=r
assert 'srt' in out
print(json.dumps(out))
'''


THEMIS_SMOKE=r'''
import json,time
from core.execution.client import CoreClient
from core.execution.themis_client import ApprovalClient
from core.execution.types import source_revision
c=CoreClient('/run/rio-execution-core/service.sock');end=time.monotonic()+25
while True:
 try:
  h=c.request('health')
  if h['ready']:break
 except (OSError,ValueError):
  if time.monotonic()>end:raise
 if time.monotonic()>end:raise ValueError('THEMIS_CORE_NOT_READY')
 time.sleep(.2)
assert not h['docker_socket_access'] and h['isolation_audit']['docker_connect']=='DENIED'
assert h['source_revision']==source_revision()
a=ApprovalClient();private=a.request('health')
assert private['themis_required'] is True and private['source_revision']==source_revision()
s=c.request('session.open')['session'];out={'health':h,'approval_health':private,'tasks':[]}
for request,expected in (('/core status','COMPLETED'),('/tools call srt_inspect '+json.dumps({'text':'1\n00:00:00,000 --> 00:00:01,000\nThemis deployment probe\n'}),'UNKNOWN')):
 t=c.request('task.submit',session=s,request=request);end=time.monotonic()+35
 while True:
  value=c.request('task.status',session=s,id=t['id'])
  if value['state'] not in ('QUEUED','RUNNING'):break
  if time.monotonic()>end:raise ValueError('THEMIS_SMOKE_TIMEOUT')
  time.sleep(.2)
 assert value['state']==expected
 out['tasks'].append({'id':t['id'],'state':value['state']})
events=c.request('task.events',session=s,after=0)
results=[e['payload']['result'] for e in events if e['kind']=='TOOL_RESULT' and e['payload']['name']=='registered.srt_inspect']
assert len(results)==1 and results[0]['code']=='USER_APPROVAL_REQUIRED' and results[0]['evidence']['commands_sent']==0
key=results[0]['request_id'];pending=a.request('pending',session=s)
assert any(r['request_id']==key and r['canonical']['name']=='registered.srt_inspect' for r in pending)
denied=a.request('deny',session=s,request_id=key)
assert denied['status']=='REJECTED' and denied['evidence']['commands_sent']==0
reconciled=c.request('tool.status',session=s,request_id=key)
assert reconciled['status']=='REJECTED' and reconciled['evidence']['commands_sent']==0
c.request('task.cancel',session=s,id=t['id'])
out.update(session=s,request_id=key,denied=denied,real_device_commands=0,approved_compute_commands=0)
print(json.dumps(out))
'''


def frontend_path(op):return Path(op.pw_dir)/'.local/bin/rio-main'


def frontend_bytes(release):
    return ('#!/bin/sh\nexec /usr/bin/python3 '+str(release/'tools/rio-runtime/nas/rio-themis.py')+' console "$@"\n').encode()


def read_frontend(op):
    path=frontend_path(op);info=path.lstat()
    if stat.S_ISLNK(info.st_mode):
        target=PROJECT/'tools/rio-runtime/nas/rio-main-client.py'
        if info.st_uid!=op.pw_uid or os.readlink(path)!=str(target):raise ValueError('UNSAFE_OPERATOR_FRONTEND')
        path=target;info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0,op.pw_uid) or info.st_mode&0o022:
        raise ValueError('UNSAFE_OPERATOR_FRONTEND')
    return path.read_bytes()


def replace_frontend(op,data):
    read_frontend(op);path=frontend_path(op)
    temporary=path.with_name('.rio-main-themis')
    root_file(temporary,data,0o755);os.replace(temporary,path)


def check_themis_release(release):
    if not re.fullmatch('/opt/rio-core/releases/[a-f0-9]{40}',str(release)):raise ValueError('IMMUTABLE_RELEASE_REQUIRED')
    entry=release/'tools/rio-runtime/nas/rio-themis.py'
    read_root_file(entry)
    as_operator(['/usr/bin/python3',str(entry),'check'])


def save_operator_report(value):
    code="""from pathlib import Path
import os,sys
os.umask(0o077)
p=Path.home()/'.local/state/rio/core-account-migration'
p.mkdir(parents=True,exist_ok=True,mode=0o700)
(p/'result.json').write_bytes(sys.stdin.buffer.read())
"""
    operator_python(code,data=json.dumps(value,ensure_ascii=False,indent=2).encode())


def select_isolated(enabled):
    code="""from pathlib import Path
import json,os,tempfile,sys
p=Path.home()/'.config/rio-execution/selection.json'
v=json.loads(sys.stdin.buffer.read());fd,name=tempfile.mkstemp(prefix='.selection-',dir=p.parent)
with os.fdopen(fd,'w') as f:json.dump(v,f);f.flush();os.fsync(f.fileno())
os.replace(name,p)
"""
    operator_python(code,data=json.dumps({'version':1,'enabled':True,'transport':'isolated' if enabled else 'user'}).encode())


def rollback(marker,*,live=None):
    if marker.get('themis_required'):raise ValueError('THEMIS_LEGACY_ROLLBACK_FORBIDDEN')
    op=pwd.getpwnam(OPERATOR);backup=Path(marker['backup']);release=Path(marker['release'])
    # Preserve the newest Core history; never restore an old pre-effect database.
    for name in (CORE_UNIT,BRIDGE_UNIT):
        system_unit('disable','--now',name,check=False)
    live=Path(live or '/var/lib/rio-core/core.sqlite3')
    if live.exists():
        exported=backup/'rollback-latest.sqlite3';snapshot_database(live,exported,0,0)
        code="""from pathlib import Path
import os,sys,sqlite3,tempfile
root=Path.home()/'.local/state/rio/core';fd,name=tempfile.mkstemp(prefix='.migration-',dir=root)
with os.fdopen(fd,'wb') as f:f.write(sys.stdin.buffer.read())
a=sqlite3.connect(name);b=sqlite3.connect(root/'core.sqlite3')
a.backup(b);b.close();a.close();os.unlink(name)
"""
        operator_python(code,release=release,data=exported.read_bytes())
    old=json.loads((backup/'selection-before.json').read_text())
    operator_python("from pathlib import Path;import sys;(Path.home()/'.config/rio-execution/selection.json').write_bytes(sys.stdin.buffer.read())",data=json.dumps(old).encode())
    if marker['user_core_enabled']:user_unit('enable','rio-execution-core.service')
    user_unit('start','rio-execution-core.service')
    marker['status']='ROLLED_BACK_HISTORY_PRESERVED';root_file(ROOT_STATE/'current.json',json.dumps(marker).encode(),0o600)
    save_operator_report(marker)


def install(commit):
    if (ROOT_STATE/'current.json').exists():raise ValueError('MIGRATION_ALREADY_RECORDED')
    op=pwd.getpwnam(OPERATOR)
    if op.pw_uid==0:raise ValueError('NONROOT_OPERATOR_REQUIRED')
    for binary in ('/usr/bin/setfacl','/usr/sbin/runuser','/usr/bin/systemctl'):
        if not Path(binary).is_file():raise ValueError('MISSING_SYSTEM_PREREQUISITE')
    if POLICY.exists():raise ValueError('EXISTING_PEER_POLICY_REQUIRES_REVIEW')
    idle_check()
    context=json.loads(operator_python('from core.execution.bridge import operator_context;import json;print(json.dumps(operator_context()))').stdout)
    release=source_release(commit)
    try:core=pwd.getpwnam(CORE)
    except KeyError:
        run(['/usr/sbin/useradd','--system','--user-group','--home-dir','/var/lib/rio-core','--shell','/usr/sbin/nologin',CORE]);core=pwd.getpwnam(CORE)
    if core.pw_uid==0 or core.pw_dir!='/var/lib/rio-core' or core.pw_shell not in ('/usr/sbin/nologin','/sbin/nologin'):
        raise ValueError('UNEXPECTED_CORE_ACCOUNT')
    if grp.getgrnam('docker').gr_gid in os.getgrouplist(CORE,core.pw_gid):raise ValueError('CORE_DOCKER_GROUP_FORBIDDEN')
    if core.pw_gid!=grp.getgrnam(CORE).gr_gid or set(os.getgrouplist(CORE,core.pw_gid))!={core.pw_gid} or core.pw_gid in {0,op.pw_gid}:
        raise ValueError('CORE_GROUPS_MUST_BE_SEPARATE')
    home=Path(core.pw_dir)
    if home.exists() and any(home.iterdir()):raise ValueError('CORE_STATE_ALREADY_EXISTS')
    home.mkdir(mode=0o700,exist_ok=True);os.chown(home,core.pw_uid,core.pw_gid);home.chmod(0o700)
    account_audit=inspect_core_account(core,release)
    root_directory(ROOT_STATE,0o700);backups=root_directory('/var/backups/rio-core',0o700)
    backup=backups/str(time.time_ns());backup.mkdir(mode=0o700)
    selection=Path(op.pw_dir)/'.config/rio-execution/selection.json'
    root_file(backup/'selection-before.json',selection.read_bytes(),0o600)
    enabled=user_unit('is-enabled','rio-execution-core.service',check=False).stdout.decode().strip()=='enabled'
    marker={'status':'INSTALLING','backup':str(backup),'release':str(release),'commit':commit,'user_core_enabled':enabled,'core_uid':core.pw_uid,'operator_uid':op.pw_uid,'account_audit':account_audit,'operator_context_before':context}
    root_file(ROOT_STATE/'current.json',json.dumps(marker).encode(),0o600)
    stopped=False
    try:
        # Re-check after preparation. No active terminal is forcibly detached.
        idle_check();user_unit('stop','rio-execution-core.service');stopped=True
        source=Path(op.pw_dir)/'.local/state/rio/core/core.sqlite3'
        snapshot_database(source,backup/'before.sqlite3',0,0)
        snapshot_database(source,home/'core.sqlite3',core.pw_uid,core.pw_gid)
        root_directory(POLICY.parent)
        policy={'version':1,'core_uid':core.pw_uid,'operator_uid':op.pw_uid,'core_socket':CORE_SOCKET,'bridge_socket':BRIDGE_SOCKET,'operator_project':str(PROJECT),'release':str(release)}
        root_file(POLICY,json.dumps(policy,indent=2).encode())
        for name,text in units(release,op,core).items():
            path=Path('/etc/systemd/system')/name
            if path.exists():raise ValueError('EXISTING_SYSTEM_UNIT_REQUIRES_REVIEW')
            root_file(path,text.encode())
        system_unit('daemon-reload');system_unit('start',BRIDGE_UNIT,CORE_UNIT)
        result=json.loads(operator_python(SMOKE,release=release).stdout)
        assert result['health']['process_uid']==core.pw_uid
        assert result['health']['isolation_audit']['operator_context']==context
        marker['smoke']=result
        user_unit('disable','rio-execution-core.service')
        system_unit('enable',BRIDGE_UNIT,CORE_UNIT)
        select_isolated(True)
        marker['status']='ISOLATED_CORE_ACTIVE'
        root_file(ROOT_STATE/'current.json',json.dumps(marker).encode(),0o600);save_operator_report(marker)
        print(json.dumps({'status':marker['status'],'core_uid':core.pw_uid,'docker_connect':account_audit['docker_connect'],'srt':'VALIDATED_OUTPUT','report':str(Path(op.pw_dir)/'.local/state/rio/core-account-migration/result.json')}))
    except BaseException:
        if stopped:rollback(marker)
        raise


RESTORE_HEALTH=r'''
import json,time
from core.execution.client import CoreClient
from core.execution.themis_client import ApprovalClient
from core.execution.types import source_revision
deadline=time.monotonic()+25
while True:
 try:
  h=CoreClient('/run/rio-execution-core/service.sock').request('health')
  a=ApprovalClient().request('health')
  if h['ready']:break
 except (OSError,ValueError):pass
 if time.monotonic()>deadline:raise ValueError('RESTORED_PAIR_NOT_READY')
 time.sleep(.2)
if (h['source_revision']!=source_revision() or a['source_revision']!=h['source_revision']
    or a['themis_required'] is not True or h['docker_socket_access'] is not False
    or h['isolation_audit']['docker_connect']!='DENIED'):
 raise ValueError('RESTORED_PAIR_MISMATCH')
print(json.dumps({'process_uid':h['process_uid'],'operator_context':h['isolation_audit']['operator_context']}))
'''


def previous_themis_release(marker,commit,op,core,policy):
    """Only the immediately preceding protected pair, never legacy or a DB restore."""
    last=marker.get('last_upgrade',{})
    if last.get('status')=='PREVIOUS_RELEASE_RESTORED_LATEST_HISTORY_PRESERVED':
        last=marker.get('last_applied_switch',{})
    if (marker.get('themis_required') is not True or last.get('themis_required') is not True
            or last.get('status') not in ('APPLIED','RECOVERED_THEMIS_LATEST_HISTORY_PRESERVED')
            or last.get('commit')!=marker['commit'] or last.get('release')!=marker['release']
            or not re.fullmatch('[0-9a-f]{40}',commit) or last.get('previous_commit')!=commit):
        raise ValueError('THEMIS_PREVIOUS_RELEASE_REQUIRED')
    backup=Path(last['backup'])
    if (backup.parent!=BACKUPS or not re.fullmatch('upgrade-[0-9]+',backup.name)
            or backup.resolve(strict=True)!=backup):
        raise ValueError('THEMIS_BACKUP_CHANGED')
    for directory in (BACKUPS,backup):
        if not directory.is_dir():raise ValueError('THEMIS_BACKUP_CHANGED')
        root_directory(directory)
    before=json.loads(read_root_file(backup/'marker-before.json'))
    release=Path(before['release'])
    if (before.get('themis_required') is not True or before.get('status')!='ISOLATED_CORE_ACTIVE'
            or before['commit']!=commit or release.name!=commit
            or (before['core_uid'],before['operator_uid'])!=(core.pw_uid,op.pw_uid)
            or json.loads(read_root_file(backup/'peers-before.json'))!={**policy,'release':str(release)}
            or read_root_file(backup/'rio-main-before')!=frontend_bytes(release)
            or any(read_root_file(backup/name)!=text.encode()
                   for name,text in units(release,op,core,themis=True).items())):
        raise ValueError('THEMIS_PREVIOUS_INSTALL_CHANGED')
    check_themis_release(release)
    if json.loads(read_root_file(release/'RELEASE.json'))['commit']!=commit:
        raise ValueError('THEMIS_RELEASE_CHANGED')
    return release


def upgrade(commit, source_project=None, *, themis=False, previous=False):
    """Replace only isolated code/units; never restore pre-effect databases."""
    marker=json.loads(read_root_file(ROOT_STATE/'current.json'))
    if marker.get('status')!='ISOLATED_CORE_ACTIVE':raise ValueError('ACTIVE_ISOLATED_CORE_REQUIRED')
    themis=themis or marker.get('themis_required',False)
    if commit==marker.get('commit'):raise ValueError('REVIEWED_COMMIT_ALREADY_ACTIVE')
    idle_check()
    op=pwd.getpwnam(OPERATOR);core=pwd.getpwnam(CORE)
    if (core.pw_uid!=marker['core_uid'] or op.pw_uid!=marker['operator_uid']
            or core.pw_dir!='/var/lib/rio-core' or core.pw_shell not in ('/usr/sbin/nologin','/sbin/nologin')
            or core.pw_gid!=grp.getgrnam(CORE).gr_gid
            or set(os.getgrouplist(CORE,core.pw_gid))!={core.pw_gid}
            or core.pw_gid in {0,op.pw_gid,grp.getgrnam('docker').gr_gid}):
        raise ValueError('CORE_ACCOUNT_BOUNDARY_CHANGED')
    # Read through the installed immutable implementation as the unprivileged
    # operator; the root entry script need not import a writable working tree.
    policy=json.loads(operator_python('from core.execution.peers import load_policy;import json;print(json.dumps(load_policy()))',
                                     release=Path(marker['release'])).stdout)
    if (policy['release']!=marker['release'] or policy['core_uid']!=core.pw_uid
            or policy['operator_uid']!=op.pw_uid or policy['operator_project']!=str(PROJECT)):
        raise ValueError('INSTALLED_POLICY_CHANGED')
    # Read-only gate before release creation, backups or service interruption.
    active_release=Path(marker['release'])
    operator_probe('REGISTRY_PREFLIGHT',REGISTRY_PREFLIGHT,release=active_release)
    # Use the running Bridge's effective settings, including systemd drop-ins.
    # A standalone process reading .env does not see those overrides.
    baseline=operator_probe('ACTIVE_CONTEXT',ACTIVE_CONTEXT,release=active_release)
    if baseline['process_uid']!=core.pw_uid:
        raise ValueError('ACTIVE_CORE_UID_MISMATCH')
    context=baseline['operator_context']
    before={name:read_root_file(SYSTEM_UNITS/name) for name in (CORE_UNIT,BRIDGE_UNIT)}
    old_policy=read_root_file(POLICY)
    if previous:
        if source_project is not None:raise ValueError('THEMIS_PREVIOUS_RELEASE_REQUIRED')
        release=previous_themis_release(marker,commit,op,core,policy)
    else:
        release=source_release(commit) if source_project is None else source_release(commit, source_project)
    if themis and not (release/'tools/rio-runtime/nas/rio-themis.py').is_file():raise ValueError('THEMIS_ENTRY_REQUIRED')
    if themis and not previous:check_themis_release(release)
    account_audit=inspect_core_account(core,release)
    root_directory(BACKUPS,0o700)
    backup=BACKUPS/('upgrade-'+str(time.time_ns()));backup.mkdir(mode=0o700)
    for name,data in before.items():root_file(backup/name,data,0o600)
    root_file(backup/'peers-before.json',old_policy,0o600)
    root_file(backup/'marker-before.json',json.dumps(marker).encode(),0o600)
    old_frontend=read_frontend(op) if themis else None
    if marker.get('themis_required'):
        expected=units(Path(marker['release']),op,core,themis=True)
        if any(before[n]!=s.encode() for n,s in expected.items()) or old_frontend!=frontend_bytes(Path(marker['release'])):
            raise ValueError('THEMIS_INSTALLED_ENTRY_CHANGED')
    if themis:
        root_file(backup/'rio-main-before',old_frontend,0o600)
        path=frontend_path(op)
        root_file(backup/'rio-main-link-before.json',json.dumps({'symlink_target':os.readlink(path) if path.is_symlink() else None}).encode(),0o600)
    attempt={'status':'PREPARED','commit':commit,'previous_commit':marker['commit'],
             'operation':'THEMIS_ROLLBACK' if previous else 'UPGRADE',
             'release':str(release),'backup':str(backup),'database_restore':False,'themis_required':themis,
             'operator_context_before':context}
    def journal(status):
        attempt['status']=status
        root_file(backup/'upgrade.json',json.dumps(attempt).encode(),0o600)
    journal('PREPARED')
    stopped=False
    try:
        idle_check()
        if themis:
            root_file(ROOT_STATE/'current.json',json.dumps({**marker,'status':'UPGRADE_RECOVERY_REQUIRED',
                      'themis_required':True,'last_upgrade':dict(attempt)}).encode(),0o600)
        stopped=True
        system_unit('stop',CORE_UNIT,BRIDGE_UNIT)
        snapshot_database(Path(core.pw_dir)/'core.sqlite3',backup/'before-core.sqlite3',0,0)
        snapshot_database(Path(op.pw_dir)/'.local/state/rio/execution-bridge/core.sqlite3',backup/'before-bridge.sqlite3',0,0)
        journal('STOPPED_HISTORY_BACKED_UP')
        if marker.get('themis_required'):
            check_switch_snapshots(backup/'before-core.sqlite3',backup/'before-bridge.sqlite3')
        root_file(POLICY,json.dumps({**policy,'release':str(release)}).encode())
        selected_units=units(release,op,core,themis=True) if themis else units(release,op,core)
        for name,text in selected_units.items():root_file(SYSTEM_UNITS/name,text.encode())
        if themis:replace_frontend(op,frontend_bytes(release))
        system_unit('daemon-reload');system_unit('start',BRIDGE_UNIT,CORE_UNIT)
        result=operator_probe('CORE_SMOKE',THEMIS_SMOKE if themis else SMOKE,release=release,backup=backup)
        if (result['health']['process_uid']!=core.pw_uid
                or result['health']['isolation_audit']['operator_context']!=context):
            raise ValueError('UPGRADE_CONTEXT_MISMATCH')
        updated={**marker,'commit':commit,'release':str(release),'smoke':result,
                 'account_audit':account_audit,'operator_context_before':context,
                 'themis_required':themis,'last_upgrade':{**attempt,'status':'APPLIED'}}
        # Keep the original migration backup: --rollback still exports the
        # newest isolated DB before returning to the legacy user Core.
        root_file(ROOT_STATE/'current.json',json.dumps(updated).encode(),0o600)
        save_operator_report(updated);journal('APPLIED')
        print(json.dumps({'status':'THEMIS_PREVIOUS_RESTORED' if previous else 'ISOLATED_CORE_UPGRADED',
                          'commit':commit,'history_preserved':True}))
    except BaseException as error:
        if isinstance(error,DeploymentProbeError):attempt['failure']=error.diagnostic
        if stopped:
            try:
                system_unit('stop',CORE_UNIT,BRIDGE_UNIT)
                if themis and not marker.get('themis_required'):
                    raise ValueError('THEMIS_STOPPED_NO_LEGACY_DOWNGRADE')
                root_file(POLICY,old_policy)
                for name,data in before.items():root_file(SYSTEM_UNITS/name,data)
                if themis:replace_frontend(op,old_frontend)
                system_unit('daemon-reload');system_unit('start',BRIDGE_UNIT,CORE_UNIT)
                if marker.get('themis_required'):
                    restored_health=operator_probe('RESTORE_HEALTH',RESTORE_HEALTH,release=active_release,backup=backup)
                    if restored_health!={'process_uid':core.pw_uid,'operator_context':context}:
                        raise ValueError('RESTORED_CONTEXT_MISMATCH')
                journal('PREVIOUS_RELEASE_RESTORED_LATEST_HISTORY_PRESERVED')
                restored={**marker,'last_upgrade':dict(attempt)}
                prior=marker.get('last_upgrade',{})
                if marker.get('themis_required') and prior.get('status') in ('APPLIED','RECOVERED_THEMIS_LATEST_HISTORY_PRESERVED'):
                    restored['last_applied_switch']=prior
                root_file(ROOT_STATE/'current.json',json.dumps(restored).encode(),0o600)
                save_operator_report(restored)
            except BaseException:
                journal('RECOVERY_REQUIRED_NO_AUTOMATIC_RETRY')
                root_file(ROOT_STATE/'current.json',json.dumps({**marker,'status':'UPGRADE_RECOVERY_REQUIRED','themis_required':themis,
                          'last_upgrade':dict(attempt)}).encode(),0o600)
                raise
        raise


def recover_themis():
    """Retry reviewed code activation, never an effect or an older database."""
    marker=json.loads(read_root_file(ROOT_STATE/'current.json'))
    if marker.get('status')!='UPGRADE_RECOVERY_REQUIRED' or marker.get('themis_required') is not True:
        raise ValueError('THEMIS_RECOVERY_RECORD_REQUIRED')
    attempt=marker['last_upgrade'];release=Path(attempt['release']);backup=Path(attempt['backup'])
    if release.name!=attempt['commit']:raise ValueError('RECOVERY_RELEASE_CHANGED')
    check_themis_release(release);idle_check()
    op=pwd.getpwnam(OPERATOR);core=pwd.getpwnam(CORE)
    if (op.pw_uid,core.pw_uid)!=(marker['operator_uid'],marker['core_uid']):raise ValueError('RECOVERY_ACCOUNTS_CHANGED')
    account=inspect_core_account(core,release)
    policy=json.loads(read_root_file(backup/'peers-before.json'))
    before=json.loads(read_root_file(backup/'marker-before.json'))
    if 'operator_context_before' in attempt:
        context=attempt['operator_context_before']
    else:
        # Compatibility for recovery journals written by previous installers.
        context=json.loads(operator_python('from core.execution.bridge import operator_context;import json;print(json.dumps(operator_context()))').stdout)
    try:
        idle_check();system_unit('stop',CORE_UNIT,BRIDGE_UNIT)
        stamp=str(time.time_ns())
        core_copy=backup/('recovery-core-'+stamp+'.sqlite3')
        bridge_copy=backup/('recovery-bridge-'+stamp+'.sqlite3')
        snapshot_database(Path(core.pw_dir)/'core.sqlite3',core_copy,0,0)
        snapshot_database(Path(op.pw_dir)/'.local/state/rio/execution-bridge/core.sqlite3',bridge_copy,0,0)
        if before.get('themis_required'):check_switch_snapshots(core_copy,bridge_copy)
        root_file(POLICY,json.dumps({**policy,'release':str(release)}).encode())
        for name,text in units(release,op,core,themis=True).items():root_file(SYSTEM_UNITS/name,text.encode())
        replace_frontend(op,frontend_bytes(release))
        system_unit('daemon-reload');system_unit('start',BRIDGE_UNIT,CORE_UNIT)
        result=operator_probe('THEMIS_RECOVERY',THEMIS_SMOKE,release=release,backup=backup)
        if result['health']['process_uid']!=core.pw_uid or result['health']['isolation_audit']['operator_context']!=context:
            raise ValueError('UPGRADE_CONTEXT_MISMATCH')
        updated={**marker,'status':'ISOLATED_CORE_ACTIVE','release':str(release),'commit':attempt['commit'],
                 'smoke':result,'account_audit':account,'last_upgrade':{**attempt,'status':'RECOVERED_THEMIS_LATEST_HISTORY_PRESERVED'}}
        root_file(ROOT_STATE/'current.json',json.dumps(updated).encode(),0o600);save_operator_report(updated)
        print(json.dumps({'status':updated['last_upgrade']['status'],'commit':updated['commit']}))
    except BaseException:
        system_unit('stop',CORE_UNIT,BRIDGE_UNIT)
        raise


def main():
    p=argparse.ArgumentParser(description='Core account migration; no PC or device commands')
    mode=p.add_mutually_exclusive_group(required=True);mode.add_argument('--install',action='store_true');mode.add_argument('--rollback',action='store_true');mode.add_argument('--upgrade',action='store_true');mode.add_argument('--recover-themis',action='store_true')
    mode.add_argument('--rollback-themis',action='store_true',help='Return only to the last protected release, keeping both live ledgers')
    p.add_argument('--commit')
    p.add_argument('--source-project',type=Path,help='Reviewed same-repository worktree; upgrade only')
    p.add_argument('--themis',action='store_true',help='Enable independent operator approval; upgrade only, no legacy downgrade')
    a=p.parse_args()
    if a.source_project is not None and not a.upgrade:raise ValueError('SOURCE_WORKTREE_UPGRADE_ONLY')
    if a.themis and not a.upgrade:raise ValueError('THEMIS_UPGRADE_ONLY')
    if os.getuid()!=0:raise SystemExit('관리자 인증이 필요합니다. 비밀번호는 채팅에 보내지 마세요.')
    if (a.install or a.upgrade or a.rollback_themis) and not a.commit:raise ValueError('REVIEWED_COMMIT_REQUIRED')
    root_directory(ROOT_STATE,0o700)
    fd=os.open(ROOT_STATE/'manager.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        meta=os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid!=0 or meta.st_mode&0o077 or meta.st_nlink!=1:
            raise ValueError('PRIVATE_MANAGER_LOCK_REQUIRED')
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('MIGRATION_ALREADY_RUNNING') from None
        if a.install:install(a.commit)
        elif a.upgrade:
            if a.themis:upgrade(a.commit,a.source_project,themis=True)
            else:upgrade(a.commit,a.source_project)
        elif a.rollback_themis:upgrade(a.commit,previous=True)
        elif a.recover_themis:recover_themis()
        else:idle_check();rollback(json.loads(read_root_file(ROOT_STATE/'current.json')))
    finally:os.close(fd)


if __name__=='__main__':main()
