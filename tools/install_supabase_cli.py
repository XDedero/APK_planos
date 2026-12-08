from pathlib import Path
import urllib.request, tarfile, io, hashlib, subprocess, sys
root=Path(__file__).resolve().parents[1]
target=root/'.tools/supabase'
target.mkdir(parents=True,exist_ok=True)
binary=target/'supabase.exe'
if not binary.exists():
    req=urllib.request.Request('https://github.com/supabase/cli/releases/latest/download/supabase_windows_amd64.tar.gz',headers={'User-Agent':'Mozilla/5.0'})
    with urllib.request.urlopen(req,timeout=120) as response:
        data=response.read()
    with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as archive:
        member=next(m for m in archive.getmembers() if Path(m.name).name=='supabase.exe')
        binary.write_bytes(archive.extractfile(member).read())
    (target/'sha256.txt').write_text(hashlib.sha256(binary.read_bytes()).hexdigest())
subprocess.run([str(binary),*sys.argv[1:]],check=True)
