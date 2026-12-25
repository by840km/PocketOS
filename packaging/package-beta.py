"""Package portable USB files, as a standalone ZIP.
No installer or manifest is required. No secrets/backups are included.
"""
import argparse,pathlib,zipfile,hashlib,json
p=argparse.ArgumentParser();p.add_argument('--runtime',default='D:/PocketOS');p.add_argument('--out',required=True);p.add_argument('--image');p.add_argument('--qemu');a=p.parse_args()
r=pathlib.Path(a.runtime);out=pathlib.Path(a.out);out.mkdir(parents=True,exist_ok=True)
archive=out/'PocketOS-0.4.0-beta.3-usb.zip'
components=[(r/'PocketOS.exe','PocketOS/PocketOS.exe'),(r/'pocketos-core.exe','PocketOS/pocketos-core.exe')]
components += [(r/n,'PocketOS/'+n) for n in ('CryptSharp.dll','CryptSharp-LICENSE.txt')]
project=pathlib.Path(__file__).resolve().parents[1]
components += [(project/n,'PocketOS/'+n) for n in ('README.md','LICENSE','THIRD_PARTY.md')]
components += [(r/'system'/n,'PocketOS/system/'+n) for n in ['vmlinuz','initrd.img']]
components += [(pathlib.Path(a.image) if a.image else r/'system/pocketos.qcow2','PocketOS/system/pocketos.qcow2')]
qemu=pathlib.Path(a.qemu) if a.qemu else r/'qemu'
if not (qemu/'qemu-system-x86_64.exe').is_file():raise ValueError('QEMU missing')
if not (qemu/'qemu-img.exe').is_file():raise ValueError('qemu-img missing: required for profile creation')
components += [(f,'PocketOS/qemu/'+f.relative_to(qemu).as_posix()) for f in qemu.rglob('*') if f.is_file() and '$PLUGINSDIR' not in f.parts and (f.suffix.lower()!='.exe' or f.name in ['qemu-system-x86_64.exe','qemu-system-x86_64w.exe','qemu-img.exe'])]
for f,name in components:
 if not f.is_file() :raise ValueError('Missing runtime file: '+str(f))
with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=1,allowZip64=True) as z:
 for f,name in components:z.write(f,name)
if archive.stat().st_size >= 2_000_000_000:raise ValueError('Archive exceeds release/push size budget')
with zipfile.ZipFile(archive) as check:
 bad=check.testzip()
 if bad is not None:raise ValueError('ZIP verification failed: '+bad)
with archive.open('rb') as stream:
 digest=hashlib.sha256()
 for block in iter(lambda:stream.read(1024*1024),b''):
  digest.update(block)
archive.with_suffix('.zip.sha256').write_text(digest.hexdigest()+'  '+archive.name+'\n',encoding='ascii')
print('Portable ZIP ready',archive,archive.stat().st_size)
