"""Pinned Bridge, trusted console and local desktop entry. Never installs units."""
import argparse
import os
from pathlib import Path
import re
import stat
import sys


def unit(release):
    if not re.fullmatch('/opt/rio-core/releases/[a-f0-9]{40}',str(release)):
        raise ValueError('IMMUTABLE_RELEASE_REQUIRED')
    return ('[Service]\nWorkingDirectory='+str(release)+'\nExecStart=\n'
            'ExecStart=/usr/bin/python3 '+str(release/'tools/rio-runtime/nas/rio-themis.py')+' bridge\n')


def checked_release():
    release=Path(__file__).resolve().parents[3]
    unit(release)
    for path in [release,*release.parents,*release.rglob('*')]:
        info=path.lstat()
        if (info.st_uid!=0 or info.st_mode&0o022 or path.is_symlink()
                or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
            raise ValueError('ROOT_PROTECTED_RELEASE_REQUIRED')
    return release


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['plan','check','bridge','console','gui'])
    parser.add_argument('--release',type=Path)
    voice=parser.add_mutually_exclusive_group()
    voice.add_argument('--voice',action='store_true')
    voice.add_argument('--text-only',action='store_true')
    args=parser.parse_args()
    if args.mode!='console' and (args.voice or args.text_only):parser.error('audio options are console-only')
    if args.mode=='plan':
        if args.release is None:parser.error('--release is required for plan')
        print(unit(args.release),end='');return
    if args.release is not None:parser.error('runtime release is pinned by the entry file')
    release=checked_release()
    if args.mode=='check':print('ROOT_PROTECTED_THEMIS_RELEASE');return
    sys.path.insert(0,str(release))
    from core.execution.peers import load_policy,CORE_SOCKET
    policy=load_policy()
    if policy['release']!=str(release):raise ValueError('THEMIS_RELEASE_CHANGED')
    if os.getuid()!=policy['operator_uid']:raise ValueError('OPERATOR_ACCOUNT_REQUIRED')
    if args.mode=='bridge':
        from core.execution.bridge import main as serve
        sys.argv=[str(__file__),'--themis'];serve();return
    from core.execution.themis_client import ApprovalClient
    from core.execution.types import source_revision
    if args.mode=='gui':
        if not sys.flags.isolated or not sys.dont_write_bytecode:
            raise ValueError('ISOLATED_DESKTOP_REQUIRED')
        from core.execution.themis_desktop import Desktop, local_display
        local_display()
        from core.execution.themis_gtk import run
        return run(Desktop(ApprovalClient(),source_revision()))
    health=ApprovalClient().request('health')
    if health.get('themis_required') is not True or health.get('source_revision')!=source_revision():
        raise ValueError('THEMIS_BRIDGE_REQUIRED')
    from dotenv import load_dotenv
    project=Path(policy['operator_project']);load_dotenv(project/'.env')
    import rio_core
    rio_core.ROOT=project
    identity=Path(os.getenv('RIO_IDENTITY_PATH',str(project/'config/identity.yaml'))).expanduser()
    rio_core.IDENTITY_PATH=identity if identity.is_absolute() else project/identity
    from main import TextVoice,read_user_input
    from core.execution.client import CoreClient
    from core.execution.console import run
    print('[THEMIS] /approvals · /approve 요청ID · /confirm 코드 [always] · /deny 요청ID')
    print('[THEMIS] /approval-status 요청ID · /approval-rules · /revoke-approval 규칙ID')
    if args.voice:
        from rio_voice import RioVoice
        with RioVoice() as voice:run(voice,client=CoreClient(CORE_SOCKET),read_input=read_user_input,direct_wake=True)
    else:run(TextVoice(),client=CoreClient(CORE_SOCKET),read_input=read_user_input,direct_wake=True)


if __name__=='__main__':main()
