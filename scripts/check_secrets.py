"""Local pre-release secret check. Emits only counts and safe filenames, never values."""
import argparse
import re
import subprocess
from pathlib import Path

PATTERNS = [re.compile(rb'\b(?:rk_|sk-)[A-Za-z0-9_-]{18,}'),re.compile(rb'\b\d{7,12}:[A-Za-z0-9_-]{25,}\b'),re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----')]


def main():
    p=argparse.ArgumentParser(); p.add_argument('--history',action='store_true'); args=p.parse_args()
    root=Path(__file__).resolve().parents[1]
    local=root/'.env'; values=[]
    if local.exists():
        for line in local.read_bytes().splitlines():
            k,sep,v=line.partition(b'=')
            if sep and k.strip() in (b'BOT_TOKEN',b'TEAM_KEY',b'DEMO_ACCESS_CODE'):
                v=v.strip().strip(b'"\'')
                if len(v)>=12 and v!=b'change-this-demo-code': values.append(v)
    def contains(data): return any(v in data for v in values) or any(p.search(data) for p in PATTERNS)
    findings=[]
    for path in root.rglob('*'):
        if not path.is_file() or path.is_symlink() or any(x in path.relative_to(root).parts for x in ('.git','.venv','venv','__pycache__','.pytest_cache')): continue
        if path.name=='.env': continue  # runtime secret file; check if tracked separately
        if contains(path.read_bytes()): findings.append(path.relative_to(root).as_posix())
    print('Potential secret matches in working files:',len(findings))
    for path in findings: print(path)
    has_git=subprocess.run(['git','-C',str(root),'rev-parse','--is-inside-work-tree'],capture_output=True).returncode==0
    history_hits=0
    if has_git:
        tracked=subprocess.run(['git','-C',str(root),'ls-files','--','.env'],capture_output=True,check=True).stdout
        if tracked: print('WARNING: .env is tracked.'); history_hits+=1
        if args.history:
            # Patch lines are scanned locally and never printed. This is a heuristic, not a full secret scanner.
            proc=subprocess.Popen(['git','-C',str(root),'log','--all','--full-history','-m','-p','--no-ext-diff','--format='],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            history_hits+=sum(1 for line in proc.stdout if line.startswith((b'+',b'-')) and contains(line))
            if proc.wait()!=0: print('History check incomplete.'); return 2
            print('Potential matches in Git history:',history_hits)
        else: print('Git history not scanned; use --history.')
    else: print('Git history unavailable: not a Git working tree.')
    return int(bool(findings or history_hits))

if __name__=='__main__': raise SystemExit(main())
