"""Build the guarded local WeCom search-field action with JDK 17 and R8 8.3.37."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile
import zipfile

R8_SHA256 = '900dfbc649519969fc5a4c7520d6b7355338e565fa1249874e0190b8d61b1199'

parser = argparse.ArgumentParser()
parser.add_argument('--java-home', required=True, type=Path)
parser.add_argument('--r8', required=True, type=Path)
parser.add_argument('--output', required=True, type=Path)
args = parser.parse_args()
if hashlib.sha256(args.r8.read_bytes()).hexdigest() != R8_SHA256:
    parser.error('unexpected R8 binary')
directory = Path(__file__).resolve().parent
probe = directory.parents[1] / 'windows-agent/scripts/probes/NativeElementsProbe.java'
with tempfile.TemporaryDirectory(prefix='wecom-native-') as scratch:
    classes = Path(scratch) / 'classes'
    dex = Path(scratch) / 'dex'
    classes.mkdir()
    dex.mkdir()
    subprocess.run([str(args.java_home/'bin/javac'), '--release', '8', '-d', str(classes),
                    str(probe), str(directory/'WecomWindowSnapshot.java'), str(directory/'WecomSearchAction.java')], check=True)
    subprocess.run([str(args.java_home/'bin/java'), '-cp', str(args.r8), 'com.android.tools.r8.D8',
                    '--min-api', '24', '--lib', str(args.java_home), '--output', str(dex),
                    *map(str, sorted(classes.glob('*.class')))], check=True)
    with zipfile.ZipFile(args.output, 'w') as archive:
        entry = zipfile.ZipInfo('classes.dex', (2026, 11, 11, 0, 0, 0))
        entry.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(entry, (dex/'classes.dex').read_bytes())
print(hashlib.sha256(args.output.read_bytes()).hexdigest())
