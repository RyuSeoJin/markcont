"""라이브러리 보안 공지 확인: 앱에 복사해 둔 라이브러리(app/vendor)와 PC 프로그램의 Rust 라이브러리

Dependabot · npm audit 은 복사해 둔 파일을 보지 못하므로, scripts/vendor-versions.json 의 버전을
GitHub 보안 공지 데이터베이스(GET /advisories?affects=패키지@버전)에 직접 물어봅니다.
PC 프로그램의 Rust 라이브러리는 Cargo.lock 을 저장소에 두지 않고 빌드할 때마다 정하므로,
설치 파일을 만들 때 Releases 에 함께 올린 Cargo.lock(가장 최근 버전)을 읽어 같은 데이터베이스에 물어봅니다.

  python scripts/vendor_advisories.py              확인만 (새 공지나 목록 어긋남이 있으면 종료 코드 1)
  python scripts/vendor_advisories.py --issue      + 이슈 열기 · 고치기 · 닫기 (GitHub Actions 에서 매주)
  python scripts/vendor_advisories.py --manifest 다른.json   다른 목록으로 확인 (시험용)
  python scripts/vendor_advisories.py --cargo-lock 파일      Releases 대신 이 Cargo.lock 으로 Rust 라이브러리 확인 (시험용)

필요한 것: GitHub CLI(gh) 로그인, 또는 GH_TOKEN 환경 변수. 파이썬 기본 라이브러리만 씀.
"""
import argparse
import collections
import concurrent.futures
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
ISSUE_TITLE = '라이브러리 보안 공지 확인 필요'
SEVERITY = {'critical': 0, 'high': 1, 'medium': 2, 'moderate': 2, 'low': 3}
RUST_WHERE = 'PC 프로그램 (Rust)'
# 막 올린 버전은 다른 운영체제 빌드가 아직 파일을 올리는 중일 수 있어, Cargo.lock 이 없어도 이만큼은 기다림
RELEASE_GRACE = datetime.timedelta(hours=3)


def gh(args, input_text=None):
    r = subprocess.run(['gh', *args], capture_output=True, text=True, encoding='utf-8', input=input_text, cwd=ROOT)
    if r.returncode != 0:
        raise RuntimeError(f'gh {" ".join(args[:3])} 실패: {r.stderr.strip()}')
    return r.stdout


def split_spec(spec):
    """"@scope/name@1.2.3" → ("@scope/name", "1.2.3")"""
    name, _, version = spec.rpartition('@')
    if not name or not version:
        raise ValueError(f'"이름@버전" 형식이 아닙니다: {spec}')
    return name, version


def targets(manifest):
    """확인할 (패키지, 버전, 들어 있는 곳) 목록"""
    out = []
    for lib in manifest['libraries']:
        out.append((lib['package'], lib['version'], lib['package']))
        for spec in lib.get('bundled', []):
            name, version = split_spec(spec)
            out.append((name, version, f'{lib["package"]} 안'))
    return out


def check_markers(manifest):
    """목록의 버전과 실제 파일이 맞는지 (파일 안에 marker 글이 있는지)"""
    problems = []
    for lib in manifest['libraries']:
        rel = lib.get('file')
        if not rel:
            continue
        path = ROOT / rel
        if not path.is_file():
            problems.append(f'`{rel}` 파일이 없습니다')
            continue
        marker = lib.get('marker', lib['version'])
        if marker not in path.read_text(encoding='utf-8', errors='replace'):
            problems.append(f'`{rel}` 안에 `{marker}` 가 없습니다. 파일을 바꿨다면 `scripts/vendor-versions.json` 의 '
                            f'{lib["package"]} 버전 · marker 도 고치세요')
    return problems


def advisories(package, version):
    """이 버전에 해당하는 공지 (철회된 것은 뺌)"""
    text = gh(['api', '--paginate', '-X', 'GET', 'advisories', '-f', 'ecosystem=npm', '-f', f'affects={package}@{version}',
               '-f', 'per_page=100', '--jq', '.[] | tojson'])
    found = [json.loads(line) for line in text.splitlines() if line.strip()]
    return [a for a in found if not a.get('withdrawn_at')]


# ---- PC 프로그램의 Rust 라이브러리 ----

def parse_version(text):
    """'1.2.3' · '1.0.0-alpha.2' → 크기를 비교할 수 있는 값 (semver 순서). 읽지 못하면 None"""
    core, _, pre = (text or '').strip().split('+', 1)[0].partition('-')
    parts = core.split('.')
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        return None
    nums = tuple(int(p) for p in parts) + (0,) * (3 - len(parts))
    if not pre:
        return nums + (1, ())
    return nums + (0, tuple((0, int(p), '') if p.isdigit() else (1, 0, p) for p in pre.split('.')))


def in_range(version, rng):
    """version 이 공지의 vulnerable_version_range(예: '>= 0.15.0, < 0.20.0')에 드는지. 읽지 못하면 None"""
    v = parse_version(version)
    if v is None:
        return None
    for part in filter(None, (p.strip() for p in (rng or '').split(','))):
        m = re.fullmatch(r'(>=|<=|>|<|=)?\s*(\S+)', part)
        b = parse_version(m.group(2)) if m else None
        if b is None:
            return None
        if not {'>=': v >= b, '<=': v <= b, '>': v > b, '<': v < b, '=': v == b}[m.group(1) or '=']:
            return False
    return True


def parse_cargo_lock(text):
    """Cargo.lock → (crates.io 등 저장소에서 받은 (이름, 버전) 목록, 그 밖의 곳(git 등)에서 받은 수).
    이 프로그램 자신처럼 source 가 없는 것은 뺌"""
    crates, other = set(), 0
    for block in re.split(r'^\[\[package\]\][ \t\r]*$', text, flags=re.M)[1:]:
        f = dict(re.findall(r'^(name|version|source)[ \t]*=[ \t]*"([^"]*)"', block, flags=re.M))
        if not f.get('source'):
            continue
        if f['source'].startswith('registry+') and f.get('name') and f.get('version'):
            crates.add((f['name'], f['version']))
        else:
            other += 1
    return sorted(crates), other


def latest_release():
    """가장 최근 Releases → (태그, 올린 때, {파일 이름: API 주소}). Releases 가 없으면 None"""
    repo = os.environ.get('GITHUB_REPOSITORY') or '{owner}/{repo}'
    try:
        rel = json.loads(gh(['api', f'repos/{repo}/releases/latest']))
    except RuntimeError as e:
        if 'Not Found' in str(e) or '404' in str(e):
            return None
        raise
    return rel.get('tag_name') or '', rel.get('published_at') or '', {a['name']: a['url'] for a in rel.get('assets') or []}


def release_asset(url):
    """Releases 에 올린 파일의 내용 (글)"""
    return gh(['api', '-H', 'Accept: application/octet-stream', re.sub(r'^https://api\.github\.com/', '', url)])


def rust_targets(manifest, lock_path=None):
    """PC 프로그램의 Rust 라이브러리 → dict(crates, other, label, note, problem)
    label: 어디서 읽었는지 (못 읽었으면 None) · note: 못 읽은 까닭 (알림만) · problem: 못 읽은 것이 문제일 때 (종료 코드 1)"""
    conf = manifest.get('rust') or {}
    asset = conf.get('release_asset', 'Cargo.lock')
    out = dict(crates=[], other=0, label=None, note=None, problem=None)
    if lock_path:
        out['crates'], out['other'] = parse_cargo_lock(pathlib.Path(lock_path).read_text(encoding='utf-8'))
        out['label'] = f'`{lock_path}`'
        return out
    rel = latest_release()
    if rel is None:
        out['note'] = 'Releases 가 없어 Rust 라이브러리는 확인하지 못했습니다'
        return out
    tag, published, assets = rel
    if asset in assets:
        out['crates'], out['other'] = parse_cargo_lock(release_asset(assets[asset]))
        if not out['crates']:
            out['problem'] = f'{tag} 의 Releases 에 올린 `{asset}` 에서 Rust 라이브러리를 하나도 읽지 못했습니다 (파일 모양이 바뀌었는지 확인하세요)'
            return out
        out['label'] = f'{tag} 의 Releases 에 올린 `{asset}`'
        return out
    msg = f'{tag} 의 Releases 에 `{asset}` 이 없어 Rust 라이브러리는 확인하지 못했습니다'
    ver, after = parse_version(tag.lstrip('v')), parse_version(conf.get('required_after'))
    try:
        age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(published.replace('Z', '+00:00'))
    except ValueError:
        age = RELEASE_GRACE
    if ver is None or after is None or ver <= after:
        out['note'] = msg + ' (이 확인을 넣기 전에 만든 버전)'
    elif age < RELEASE_GRACE:
        out['note'] = msg + ' (방금 올린 버전이라 아직 올리는 중일 수 있음)'
    else:
        out['problem'] = msg + '. `release.yml` 의 「Rust 라이브러리 목록(Cargo.lock) 올리기」 단계가 실패했는지 확인하세요'
    return out


def rust_advisories(crates):
    """Cargo.lock 의 라이브러리에 해당하는 공지 → [(공지, 이름, 버전)]
    80개씩 묶어 묻고, 공지의 버전 범위로 어느 버전이 해당하는지 가림 (범위를 읽지 못하면 해당하는 것으로 봄)"""
    found = {}
    for i in range(0, len(crates), 80):
        args = ['api', '--paginate', '-X', 'GET', 'advisories', '-f', 'ecosystem=rust', '-f', 'per_page=100']
        for name, version in crates[i:i + 80]:
            args += ['-f', f'affects[]={name}@{version}']
        for line in gh(args + ['--jq', '.[] | tojson']).splitlines():
            if line.strip():
                a = json.loads(line)
                if not a.get('withdrawn_at'):
                    found[a['ghsa_id']] = a
    versions = collections.defaultdict(list)
    for name, version in crates:
        versions[name].append(version)
    hits = {}
    for a in found.values():
        names = [((v.get('package') or {}).get('name'), v.get('vulnerable_version_range'))
                 for v in a.get('vulnerabilities') or [] if (v.get('package') or {}).get('ecosystem') in (None, 'rust')]
        mine = {(a['ghsa_id'], name, version): (a, name, version)
                for name, rng in names for version in versions.get(name, []) if in_range(version, rng) is not False}
        if not mine:
            # GitHub 은 해당한다고 했는데 범위로 가리지 못함: 이 공지에 나온 라이브러리를 모두 보여 줌 (빠뜨리지 않게)
            mine = {(a['ghsa_id'], name, version): (a, name, version) for name, _ in names for version in versions.get(name, [])}
        hits.update(mine)
    return list(hits.values())


# ---- 결과 ----

def make_row(a, package, version, where):
    fixes = sorted({v.get('first_patched_version') for v in a.get('vulnerabilities') or []
                    if (v.get('package') or {}).get('name') == package and v.get('first_patched_version')})
    return {
        'ghsa': a['ghsa_id'], 'cve': a.get('cve_id') or '', 'severity': a.get('severity') or '',
        'summary': a.get('summary') or '', 'url': a.get('html_url') or '',
        'package': package, 'version': version, 'where': where, 'fix': ', '.join(fixes) or '없음',
    }


def scan(manifest, rust):
    reviewed = {(r['ghsa'], r['package'], r['version']): r for r in manifest.get('reviewed', [])}
    items = targets(manifest)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda t: advisories(t[0], t[1]), items))
    hits = [(a, package, version, where) for (package, version, where), found in zip(items, results) for a in found]
    hits += [(a, name, version, RUST_WHERE) for a, name, version in rust_advisories(rust['crates'])]
    new, skipped, used = [], [], set()
    for a, package, version, where in hits:
        row = make_row(a, package, version, where)
        key = (row['ghsa'], package, version)
        if key in reviewed:
            used.add(key)
            skipped.append({**row, 'reason': reviewed[key].get('reason', '')})
        else:
            new.append(row)
    order = lambda r: (SEVERITY.get(r['severity'], 9), r['package'], r['ghsa'])
    # Rust 라이브러리를 읽지 못한 때는 그쪽 검토 기록을 「더 이상 나오지 않음」으로 보지 않음
    stale = [r for key, r in reviewed.items() if key not in used and (rust['label'] or r.get('ecosystem') != 'rust')]
    return sorted(new, key=order), sorted(skipped, key=order), stale, len(items)


def cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def report(new, skipped, stale, problems, count, rust):
    if rust['label']:
        pc = f'- PC 프로그램: {rust["label"]} 의 Rust 라이브러리 {len(rust["crates"])}개'
    elif rust['problem']:
        pc = '- PC 프로그램: Rust 라이브러리를 확인하지 못했습니다 (아래 「확인하지 못함」)'
    else:
        pc = f'- PC 프로그램: {rust["note"]}'
    lines = ['## 라이브러리 보안 공지 확인', '', 'GitHub 보안 공지와 맞춰 본 것:', '',
             f'- 웹 앱: `scripts/vendor-versions.json` 의 라이브러리 {count}개 (`app/vendor` 에 복사해 둔 것, 다른 파일 안에 묶인 것 포함)',
             pc, '']
    if rust['other']:
        lines += [f'crates.io 같은 저장소가 아닌 곳(git 등)에서 받은 Rust 라이브러리 {rust["other"]}개는 확인하지 않았습니다.', '']
    if problems:
        lines += ['### 목록과 파일이 어긋남', ''] + [f'- {p}' for p in problems] + ['']
    if rust['problem']:
        lines += ['### 확인하지 못함', '', f'- {rust["problem"]}', '']
    if new:
        lines += [f'### 확인이 필요한 공지 ({len(new)}건)', '',
                  '| 심각도 | 패키지 | 들어 있는 곳 | 공지 | 고친 버전 | 내용 |', '|:---|:---|:---|:---|:---|:---|']
        for r in new:
            ids = f'[{r["ghsa"]}]({r["url"]})' + (f' {r["cve"]}' if r['cve'] else '')
            lines.append(f'| {r["severity"]} | {cell(r["package"])}@{r["version"]} | {cell(r["where"])} | {ids} | {cell(r["fix"])} | {cell(r["summary"])} |')
        lines += ['', '처리 방법:',
                  '- 웹 앱(`app/vendor`)이고 markcont 에 해당하면: `app/vendor` 의 파일을 고친 버전으로 바꾸고 `scripts/vendor-versions.json` 의 버전도 고칩니다 '
                  '(다른 라이브러리 안에 묶인 것이면 그 라이브러리를 올립니다).',
                  f'- {RUST_WHERE} 이면: tauri 등을 통해 들어온 라이브러리입니다. 고친 버전이 Cargo 가 바꿔 받을 수 있는 범위면'
                  '(예: 1.2.3 → 1.2.4, 0.18.1 → 0.18.2) 다음 설치 파일을 만들 때 저절로 들어갑니다 (Cargo.lock 을 저장소에 두지 않아 '
                  '빌드할 때마다 그때의 최신 버전을 받음). 큰 버전이 바뀌어야 하면 그것을 쓰는 라이브러리(tauri 등)가 먼저 올라가야 합니다.',
                  '- 해당하지 않으면(쓰지 않는 기능 · 옵션 등): 이유를 적어 `scripts/vendor-versions.json` 의 `reviewed` 에 넣습니다 '
                  '(Rust 라이브러리면 `"ecosystem": "rust"` 도 붙임).', '']
    if not problems and not new and not rust['problem']:
        lines += ['확인이 필요한 공지가 없습니다.', '']
    if skipped:
        lines += [f'<details><summary>검토해서 건너뛴 공지 ({len(skipped)}건)</summary>', '',
                  '| 공지 | 패키지 | 들어 있는 곳 | 건너뛴 이유 |', '|:---|:---|:---|:---|']
        lines += [f'| [{r["ghsa"]}]({r["url"]}) | {cell(r["package"])}@{r["version"]} | {cell(r["where"])} | {cell(r["reason"])} |' for r in skipped]
        lines += ['', '</details>', '']
    if stale:
        lines += ['검토 기록 중 지금 버전에는 더 이상 나오지 않는 것 (지워도 됩니다): '
                  + ', '.join(f'{r["ghsa"]} ({r["package"]}@{r["version"]})' for r in stale), '']
    if os.environ.get('GITHUB_RUN_ID'):
        url = f'{os.environ.get("GITHUB_SERVER_URL", "https://github.com")}/{os.environ.get("GITHUB_REPOSITORY")}/actions/runs/{os.environ["GITHUB_RUN_ID"]}'
        lines += [f'확인한 실행: {url}', '']
    return '\n'.join(lines)


def sync_issue(body, has_problems):
    """확인할 것이 있으면 이슈를 열거나 고치고(바뀌면 댓글로 알림), 없으면 열린 이슈를 닫음"""
    repo = os.environ.get('GITHUB_REPOSITORY')
    base = ['--repo', repo] if repo else []
    listed = json.loads(gh(['issue', 'list', *base, '--state', 'open', '--search', f'"{ISSUE_TITLE}" in:title',
                            '--json', 'number,title,body', '--limit', '20']))
    # 예전 제목 「… (app/vendor)」 로 열린 이슈도 같은 것으로 봄 (고칠 때 새 제목으로 바꿈)
    mine = [i for i in listed if i['title'].startswith(ISSUE_TITLE)]
    if has_problems:
        if not mine:
            print('이슈를 열었습니다:', gh(['issue', 'create', *base, '--title', ISSUE_TITLE, '--body-file', '-'], body).strip())
            return
        num = str(mine[0]['number'])
        # "확인한 실행" 줄만 다른 것은 바뀐 것으로 보지 않음
        same = lambda t: '\n'.join(l for l in (t or '').strip().splitlines() if not l.startswith('확인한 실행:'))
        if same(mine[0]['body']) != same(body):
            gh(['issue', 'edit', num, *base, '--title', ISSUE_TITLE, '--body-file', '-'], body)
            gh(['issue', 'comment', num, *base, '--body', '확인 결과가 바뀌어 본문을 새로 고쳤습니다. (자동 확인)'])
            print(f'이슈 #{num} 를 새 결과로 고쳤습니다')
        else:
            print(f'이슈 #{num} 와 결과가 같습니다')
    else:
        for issue in mine:
            gh(['issue', 'close', str(issue['number']), *base, '--comment', '지금은 확인이 필요한 공지가 없습니다. (자동 확인)'])
            print(f'이슈 #{issue["number"]} 를 닫았습니다')


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    ap = argparse.ArgumentParser(description='app/vendor 라이브러리와 PC 프로그램 Rust 라이브러리의 보안 공지 확인')
    ap.add_argument('--manifest', default=str(ROOT / 'scripts' / 'vendor-versions.json'))
    ap.add_argument('--cargo-lock', help='Releases 대신 이 Cargo.lock 으로 Rust 라이브러리 확인 (시험용)')
    ap.add_argument('--issue', action='store_true', help='결과에 따라 GitHub 이슈를 열기 · 고치기 · 닫기')
    args = ap.parse_args()

    manifest = json.loads(pathlib.Path(args.manifest).read_text(encoding='utf-8'))
    problems = check_markers(manifest)
    rust = rust_targets(manifest, args.cargo_lock)
    new, skipped, stale, count = scan(manifest, rust)
    body = report(new, skipped, stale, problems, count, rust)
    print(body)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as f:
            f.write(body + '\n')
    failed = bool(new or problems or rust['problem'])
    if args.issue:
        sync_issue(body, failed)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
