"""Preview or restore source files backed up by the 2026-11-26 WhatsApp audit."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / 'backups' / 'whatsapp_audit_20261126'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Restore the listed source files. Stop JARVIS first.')
    args = parser.parse_args()
    manifest = json.loads((BACKUP / 'manifest.json').read_text(encoding='utf-8'))
    planned = []
    for record in manifest['original_files']:
        source = (BACKUP / record['path']).resolve()
        target = (ROOT / record['path']).resolve()
        if not source.is_relative_to(BACKUP.resolve()) or not target.is_relative_to(ROOT.resolve()):
            raise ValueError('Backup path is outside this workspace.')
        if digest(source) != record['before_sha256']:
            raise ValueError('Backup checksum mismatch: ' + record['path'])
        if not target.is_file() or digest(target) != record['before_sha256']:
            planned.append((source, target, record))
    for source, target, record in planned:
        print(('Restoring ' if args.apply else 'Would restore ') + record['path'])
        if args.apply:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if digest(target) != record['before_sha256']:
                raise OSError('Restore verification failed: ' + record['path'])
    print(f'{len(planned)} source files ' + ('restored and verified.' if args.apply else 'would change. Use --apply to restore.'))
    print('New helpers, diagnostics, tests and this report remain; the original loaders skip the helpers.')


if __name__ == '__main__':
    main()
