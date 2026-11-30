import argparse
import re
import shutil
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description='Join all numbered raw file parts')
    parser.add_argument('first', type=Path, help='First part, e.g. movie.mp4.001')
    parser.add_argument('--count', type=int, required=False, help='Expected number of parts from captions')
    args = parser.parse_args()
    first = args.first
    match = re.fullmatch(r'(.+)\.(0+1)', first.name)
    if not match or not first.is_file():
        parser.error('Provide the existing first numbered part')
    name, suffix = match.groups()
    width = len(suffix)
    parts = sorted((int(p.name[len(name)+1:]), p) for p in first.parent.iterdir()
                   if p.is_file() and re.fullmatch(re.escape(name)+r'\.\d{'+str(width)+r'}', p.name))
    if [i for i, _ in parts] != list(range(1, len(parts)+1)) or (args.count is not None and len(parts) != args.count):
        parser.error('Missing parts or unexpected part count')
    out = first.with_name(name)
    with out.open('xb') as dst:
        for _, p in parts:
            with p.open('rb') as src:
                shutil.copyfileobj(src, dst, 4*1024*1024)
    print(f'Joined {len(parts)} parts into {out}')


if __name__ == '__main__':
    main()
