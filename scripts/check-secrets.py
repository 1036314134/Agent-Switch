"""Check Git candidate files for private runtime data and common textual secrets."""
from __future__ import annotations

import argparse
from collections import Counter
import math
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


PRIVATE_DIRECTORIES = {
    '.runtime', '.scratch', '.task-tmp', '.test-tmp', '.test-ui', '.venv',
    'venv', 'env', 'dist', 'build', 'node_modules', '__pycache__',
    '.pytest_cache', '.mypy_cache', '.ruff_cache', '.idea', '.vscode',
    '.codex', '.claude', 'secrets', 'backups', 'profiles', 'browser-profile',
    'browser-profiles', 'user-data',
}
PRIVATE_FILENAMES = {
    'auth.json', 'state.json', 'research-tasks.json', 'credentials.json', 'accounts.json',
    '.instance.lock', 'local state', 'login data', 'cookies', 'history', 'web data',
}
PRIVATE_SUFFIXES = {
    '.dpapi', '.sqlite', '.sqlite3', '.db', '.log', '.jsonl', '.zst', '.har',
    '.pem', '.key', '.p12', '.pfx', '.kdbx', '.pyc', '.pyo',
    '.exe', '.dll', '.zip', '.7z', '.rar', '.tar', '.gz',
}
# These two existing project icons are manually reviewed binary assets.
BINARY_ASSETS = {'assets/app.ico': b'\x00\x00\x01\x00', 'web/codex.png': b'\x89PNG\r\n\x1a\n'}
SECRET_PATTERNS = (
    ('private key', re.compile(r'-----BEGIN (?:[A-Z ]+)?PRIVATE KEY-----')),
    ('provider or GitHub token', re.compile(
        r'\b(?:sk-(?:proj-|ant-api\d{2}-)?[A-Za-z0-9_-]{16,}'
        r'|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}'
        r'|AIza[A-Za-z0-9_-]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b')),
    ('JWT credential', re.compile(
        r'\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b')),
    ('credential in URL', re.compile(r'\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@', re.I)),
)
EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})')
USER_PATH = re.compile(r'(?:[A-Za-z]:[\\/]+Users[\\/]+|/(?:Users|home)/)([^\s\\/"\x27]+)')
LITERAL_CREDENTIAL = re.compile(
    r'\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|'
    r'password|authorization|cookie|credential)["\x27]?\s*[:=]\s*'
    r'["\x27]([^"\x27\r\n]+)["\x27]', re.I)
EXAMPLE_DOMAINS = {'example.com', 'example.org', 'example.net', 'localhost'}


def example_domain(domain):
    domain = domain.casefold().rstrip('.')
    return domain in EXAMPLE_DOMAINS or domain.endswith(('.test', '.example', '.invalid'))


def private_path(name):
    parts = PurePosixPath(name.replace('\\', '/')).parts
    lower = [part.casefold() for part in parts]
    if any(part in PRIVATE_DIRECTORIES for part in lower[:-1]):
        return True
    if not lower:
        return True
    filename = lower[-1]
    return (
        filename in PRIVATE_FILENAMES
        or (filename.startswith('.env') and filename not in {'.env.example', '.env.sample'})
        or filename.endswith(('-journal', '-wal', '-shm'))
        or PurePosixPath(filename).suffix in PRIVATE_SUFFIXES
    )


def example_value(value):
    lower = value.casefold()
    words = re.split(r'[-_\s=;:.]+', lower)
    return (
        '<' in value or '{' in value
        or any(word in {'example', 'demo', 'dummy', 'fake', 'fixture', 'test',
                        'placeholder', 'redacted', 'hidden'} for word in words)
    )


def entropy(value):
    counts = Counter(value)
    return -sum((count / len(value)) * math.log2(count / len(value)) for count in counts.values())


def scan_blob(name, data):
    if private_path(name):
        return [(1, 'private data or generated file')]
    signature = BINARY_ASSETS.get(name.replace('\\', '/'))
    if signature and data.startswith(signature):
        return []
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return [(1, 'unreviewed binary or non-UTF-8 file')]
    if '\x00' in text:
        return [(1, 'unreviewed binary file')]
    findings = []

    def add(match, kind):
        findings.append((text.count('\n', 0, match.start()) + 1, kind))

    for kind, pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            if kind == 'credential in URL' and name.replace('\\', '/').startswith('tests/'):
                host = re.match(r'([^/:\s"\x27<>]+)', text[match.end():])
                if host and (example_domain(host.group(1)) or host.group(1) == '127.0.0.1'):
                    continue
            add(match, kind)
    for match in EMAIL.finditer(text):
        domain = match.group(1).casefold()
        if not example_domain(domain):
            add(match, 'non-example email address')
    for match in USER_PATH.finditer(text):
        username = match.group(1)
        if not example_value(username) and username.casefold() not in {'public', 'default', 'username', 'user', '~'} and not username.startswith(('$', '%')):
            add(match, 'machine-specific user directory')
    for match in LITERAL_CREDENTIAL.finditer(text):
        value = match.group(1)
        test_sentinel = name.replace('\\', '/').startswith('tests/') and re.search(r'(^|[-_])not([-_]|$)', value, re.I)
        if not test_sentinel and len(value) >= 20 and value.isascii() and not any(c.isspace() for c in value) and not example_value(value) and entropy(value) >= 3.5:
            add(match, 'high-entropy credential literal')
    return sorted(set(findings))


def git(root, *args):
    result = subprocess.run(['git', *args], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError('Git inspection failed; no content was displayed.')
    return result.stdout


def candidates(root, mode):
    if mode == 'worktree':
        names = git(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
        for raw in sorted(set(names.split(b'\0')) - {b''}):
            name = raw.decode('utf-8')
            file = root / name
            if file.is_symlink():
                yield name, b'\0symlink requires manual review'
            elif file.is_file():
                yield name, file.read_bytes()
        return
    if mode == 'staged':
        names = git(root, 'diff', '--cached', '--name-only', '--diff-filter=ACMT', '--no-renames', '-z')
        for raw in names.split(b'\0'):
            if not raw:
                continue
            name = raw.decode('utf-8')
            metadata = git(root, 'ls-files', '--stage', '-z', '--', name).split(b'\t', 1)[0]
            if metadata.startswith(b'120000 ') or metadata.startswith(b'160000 '):
                yield name, b'\0symlink or submodule requires manual review'
            else:
                yield name, git(root, 'show', ':' + name)
        return
    seen = set()
    for revision in git(root, 'rev-list', '--all').splitlines():
        for record in git(root, 'ls-tree', '-r', '-z', revision.decode('ascii')).split(b'\0'):
            if not record:
                continue
            metadata, raw_name = record.split(b'\t', 1)
            mode, kind, object_id = metadata.split()
            pair = (raw_name, object_id)
            if pair in seen:
                continue
            seen.add(pair)
            name = raw_name.decode('utf-8')
            if mode == b'120000' or kind != b'blob':
                yield name, b'\0symlink or submodule requires manual review'
            else:
                yield name, git(root, 'cat-file', 'blob', object_id.decode('ascii'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for mode in ('staged', 'worktree', 'history'):
        group.add_argument('--' + mode, dest='mode', action='store_const', const=mode)
    parser.set_defaults(mode='staged')
    args = parser.parse_args(argv)
    try:
        root = Path(git(Path.cwd(), 'rev-parse', '--show-toplevel').decode('utf-8').strip())
        checked = 0
        problems = []
        for name, data in candidates(root, args.mode):
            checked += 1
            problems.extend((name, line, kind) for line, kind in scan_blob(name, data))
    except (OSError, RuntimeError, UnicodeError, ValueError):
        print('Privacy check could not inspect the requested files; commit blocked.', file=sys.stderr)
        return 1
    if problems:
        print('Privacy check blocked: only paths, line numbers and issue types are shown.', file=sys.stderr)
        for name, line, kind in problems:
            print(f'{name}:{line}: {kind}', file=sys.stderr)
        return 1
    print(f'Privacy check passed: {checked} {args.mode} file versions checked.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
