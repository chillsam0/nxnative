#!/usr/bin/env python3
"""Fetch, build, and validate nxnative achievements.tsv catalogs and icons.

Generates dm/games/<title_id>/achievements.tsv and achievements_icons/<id>[_locked].jpg
from Steam achievement metadata + global player unlock percentages, or validates existing
catalogs offline.

Usage:
  # Fetch via Steam Web API (set STEAM_API_KEY or pass --steam-key):
  python win/fetch_achievements.py --steam-app 3699590 --title-id 0100217023F6C000 --game-name "Well Dweller"

  # Fetch global % + names/descriptions/icons without an API key (Steam Community stats page):
  python win/fetch_achievements.py --steam-app 3699590 --title-id 0100217023F6C000

  # Validate one or all bundled catalogs:
  python win/fetch_achievements.py --validate
  python win/fetch_achievements.py --validate dm/games/0100217023F6C000/achievements.tsv
"""
import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WIN = Path(__file__).resolve().parent
REPO = WIN.parent

VALID_VTYPES = {'u8', 'u16', 'u32', 'u64', 'i32', 's32', 'i64', 's64', 'f32', 'f64'}
VALID_OPS = ('==', '!=', '>=', '<=', '>', '<', '&')


def _clean_field(s: str) -> str:
    return ' '.join((s or '').replace('\t', ' ').replace('\r', ' ').replace('\n', ' ').split())


def sanitize_icon_stem(aid: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '_', aid.strip()) or 'achievement'


def format_tsv(entries: list[dict], *, header_comments: list[str] | None = None) -> str:
    lines = []
    for c in header_comments or ():
        lines.append(c if c.startswith('#') else f'# {c}')
    lines.append('# Columns: id\ttitle\tdescription\tglobal_pct\thidden\ttrigger')
    lines.append('id\ttitle\tdescription\tglobal_pct\thidden\ttrigger')
    for e in entries:
        aid = _clean_field(e['id'])
        title = _clean_field(e['title'])
        desc = _clean_field(e.get('description', ''))
        pct = float(e.get('global_pct', 0.0) or 0.0)
        pct_s = f'{pct:.1f}' if pct > 0.0 else '0.0'
        hidden = '1' if e.get('hidden') else '0'
        trigger = _clean_field(e.get('trigger', 'hook') or 'hook')
        lines.append(f'{aid}\t{title}\t{desc}\t{pct_s}\t{hidden}\t{trigger}')
    return '\n'.join(lines) + '\n'


def _validate_mem_cond(cond: str) -> str | None:
    s = cond.strip()
    if s.startswith('delta:'):
        s = s[6:]
    if ':' not in s:
        return f'missing vtype colon in mem condition {cond!r}'
    vt, rest = s.split(':', 1)
    if vt not in VALID_VTYPES:
        return f'unknown vtype {vt!r} in {cond!r}'
    # Skip -> arrows when searching for comparison operator
    scan = rest.replace('->', '  ')
    if not any(op in scan for op in VALID_OPS):
        return f'missing comparison operator in mem condition {cond!r}'
    return None


def _validate_save_cond(cond: str) -> str | None:
    s = cond.strip()
    if s.startswith('exists:'):
        return None if s[7:].strip() else f'empty path in {cond!r}'
    if s.startswith('contains:'):
        parts = s[9:].split(':', 1)
        return None if len(parts) == 2 and parts[0].strip() and parts[1] else f'invalid contains condition {cond!r}'
    if ':' not in s or '@' not in s:
        return f'invalid save condition {cond!r}'
    vt, rest = s.split(':', 1)
    if vt not in VALID_VTYPES:
        return f'unknown vtype {vt!r} in {cond!r}'
    rel, expr = rest.split('@', 1)
    if not rel.strip() or not any(op in expr for op in VALID_OPS):
        return f'invalid save offset expression {cond!r}'
    return None


def validate_trigger(trig: str) -> str | None:
    t = (trig or '').strip()
    if not t or t == 'hook':
        return None
    if t.startswith('hook:'):
        return None if t[5:].strip() else 'empty hook:<match_id>'
    if t.startswith('mem:'):
        conds = [c.strip() for c in t[4:].split('&&') if c.strip()]
        if not conds:
            return 'empty mem: trigger'
        for c in conds:
            err = _validate_mem_cond(c)
            if err:
                return err
        return None
    if t.startswith('save:'):
        conds = [c.strip() for c in t[5:].split('&&') if c.strip()]
        if not conds:
            return 'empty save: trigger'
        for c in conds:
            err = _validate_save_cond(c)
            if err:
                return err
        return None
    return f'unsupported trigger prefix {t!r}'


def validate_catalog(tsv_path: Path, *, check_icons: bool = True) -> tuple[list[dict], list[str]]:
    """Parse and validate an achievements.tsv file. Returns (entries, errors)."""
    errors: list[str] = []
    entries: list[dict] = []
    seen_ids: set[str] = set()
    try:
        text = tsv_path.read_text(encoding='utf-8')
    except Exception as exc:
        return [], [f'{tsv_path}: failed to read UTF-8 ({exc})']

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith(('id\t', 'ID\t')):
            continue
        cols = raw.split('\t')
        if len(cols) < 3 or len(cols) > 6:
            errors.append(f'{tsv_path}:{lineno}: expected 3..6 tab-separated columns, got {len(cols)}')
            continue
        aid = cols[0].strip()
        title = cols[1].strip()
        desc = cols[2].strip()
        if not aid or not title:
            errors.append(f'{tsv_path}:{lineno}: empty id or title')
            continue
        if len(aid.encode('utf-8')) >= 64:
            errors.append(f'{tsv_path}:{lineno}: id {aid!r} exceeds 63-byte host buffer')
        if aid in seen_ids:
            errors.append(f'{tsv_path}:{lineno}: duplicate achievement id {aid!r}')
        seen_ids.add(aid)

        pct = 0.0
        if len(cols) >= 4 and cols[3].strip():
            try:
                pct = float(cols[3].strip())
                if not (0.0 <= pct <= 100.0):
                    errors.append(f'{tsv_path}:{lineno}: global_pct {pct} out of [0, 100]')
            except ValueError:
                errors.append(f'{tsv_path}:{lineno}: non-numeric global_pct {cols[3]!r}')

        hidden = False
        if len(cols) >= 5 and cols[4].strip():
            if cols[4].strip() not in ('0', '1'):
                errors.append(f'{tsv_path}:{lineno}: hidden column must be 0 or 1, got {cols[4]!r}')
            hidden = cols[4].strip() == '1'

        trig = cols[5].strip() if len(cols) >= 6 else 'hook'
        terr = validate_trigger(trig)
        if terr:
            errors.append(f'{tsv_path}:{lineno}: {terr}')

        entries.append({
            'id': aid, 'title': title, 'description': desc,
            'global_pct': pct, 'hidden': hidden, 'trigger': trig,
        })

    if not entries:
        errors.append(f'{tsv_path}: catalog contains zero achievement rows')
    if len(entries) > 256:
        errors.append(f'{tsv_path}: {len(entries)} entries exceed host ACH_MAX (256)')

    icons_dir = tsv_path.parent / 'achievements_icons'
    if check_icons and icons_dir.is_dir():
        for e in entries:
            aid = e['id']
            if not any((icons_dir / f'{aid}{ext}').is_file() for ext in ('.png', '.jpg')):
                errors.append(f'{tsv_path}: missing unlocked icon for {aid!r} in {icons_dir}')

    return entries, errors


def _http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': 'nxnative-fetch-achievements/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_steam_global_pcts(app_id: int) -> dict[str, float]:
    url = (
        'https://api.steampowered.com/ISteamUserStats/'
        f'GetGlobalAchievementPercentagesForApp/v2/?gameid={int(app_id)}'
    )
    data = json.loads(_http_get(url).decode('utf-8'))
    out = {}
    for row in data.get('achievementpercentages', {}).get('achievements', []):
        name = str(row.get('name', '')).strip()
        if name:
            out[name] = round(float(row.get('percent', 0.0)), 1)
    return out


def fetch_steam_schema(app_id: int, api_key: str, lang: str = 'english') -> list[dict]:
    qs = urllib.parse.urlencode({'key': api_key, 'appid': int(app_id), 'l': lang})
    url = f'https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?{qs}'
    data = json.loads(_http_get(url).decode('utf-8'))
    achs = data.get('game', {}).get('availableGameStats', {}).get('achievements', [])
    out = []
    for a in achs:
        out.append({
            'id': str(a.get('name', '')).strip(),
            'title': _clean_field(a.get('displayName', '')),
            'description': _clean_field(a.get('description', '')),
            'hidden': bool(a.get('hidden', 0)),
            'icon': str(a.get('icon', '')).strip(),
            'icongray': str(a.get('icongray', '')).strip(),
        })
    return out


def fetch_steam_community_fallback(app_id: int) -> list[dict]:
    """Keyless fallback scraping Steam Community's public global achievements page."""
    url = f'https://steamcommunity.com/stats/{int(app_id)}/achievements/?l=english'
    page = _http_get(url).decode('utf-8', errors='replace')
    blocks = re.split(r'<div class="achieveRow\b', page)[1:]
    out = []
    for idx, blk in enumerate(blocks, 1):
        m_img = re.search(r'<img[^>]+src="([^"]+)"', blk)
        m_pct = re.search(r'class="achievePercent"[^>]*>\s*([0-9.]+)%', blk)
        m_h3 = re.search(r'<h3[^>]*>(.*?)</h3>', blk, re.S)
        m_h5 = re.search(r'<h5[^>]*>(.*?)</h5>', blk, re.S)
        if not m_h3:
            continue
        title = _clean_field(html.unescape(re.sub(r'<[^>]+>', '', m_h3.group(1))))
        desc = _clean_field(html.unescape(re.sub(r'<[^>]+>', '', m_h5.group(1)))) if m_h5 else ''
        pct = float(m_pct.group(1)) if m_pct else 0.0
        slug = re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_')[:40] or f'ach_{idx:02d}'
        out.append({
            'id': f'{idx:02d}_{slug}',
            'title': title,
            'description': desc,
            'global_pct': pct,
            'hidden': desc == '',
            'icon': html.unescape(m_img.group(1)) if m_img else '',
            'icongray': '',
        })
    return out


def download_icons(entries: list[dict], icons_dir: Path) -> int:
    icons_dir.mkdir(parents=True, exist_ok=True)
    saved = 0
    for e in entries:
        stem = sanitize_icon_stem(e['id'])
        for key, suffix in (('icon', ''), ('icongray', '_locked')):
            url = e.get(key) or ''
            if not url:
                continue
            ext = '.png' if url.lower().endswith('.png') else '.jpg'
            dest = icons_dir / f'{stem}{suffix}{ext}'
            if dest.is_file() and dest.stat().st_size > 0:
                continue
            try:
                dest.write_bytes(_http_get(url))
                saved += 1
            except urllib.error.URLError as exc:
                print(f'warn: icon download failed for {e["id"]} ({url}): {exc}', file=sys.stderr)
    return saved


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Fetch or validate nxnative achievements.tsv catalogs')
    ap.add_argument('--validate', nargs='*', metavar='TSV', help='Validate specified achievements.tsv files (or all under dm/games)')
    ap.add_argument('--steam-app', type=int, help='Steam App ID to fetch achievements from')
    ap.add_argument('--steam-key', default=os.environ.get('STEAM_API_KEY', ''), help='Steam Web API key (optional; uses public community page if omitted)')
    ap.add_argument('--title-id', help='Switch base Title ID (writes to dm/games/<title-id>/ unless --out is given)')
    ap.add_argument('--game-name', default='', help='Human-readable game name for the header comment')
    ap.add_argument('--out', type=Path, help='Output directory (defaults to dm/games/<title-id>)')
    ap.add_argument('--trigger', default='hook', help='Default trigger column value (default: hook)')
    ap.add_argument('--no-icons', action='store_true', help='Skip downloading achievement icons')
    args = ap.parse_args(argv)

    if args.validate is not None:
        paths = [Path(p) for p in args.validate] if args.validate else sorted((REPO / 'dm/games').glob('*/achievements.tsv'))
        if not paths:
            print('No achievements.tsv catalogs found.')
            return 0
        all_errs = []
        for p in paths:
            entries, errs = validate_catalog(p)
            status = 'OK' if not errs else 'FAIL'
            print(f'[{status}] {p}: {len(entries)} entries' + (f' ({len(errs)} error(s))' if errs else ''))
            all_errs.extend(errs)
        for err in all_errs:
            print(f'  ERROR: {err}', file=sys.stderr)
        return 1 if all_errs else 0

    if not args.steam_app:
        ap.error('specify --validate or --steam-app <appid>')

    out_dir = args.out or (REPO / 'dm/games' / args.title_id.upper() if args.title_id else None)
    if not out_dir:
        ap.error('specify --title-id or --out')

    pcts = {}
    try:
        pcts = fetch_steam_global_pcts(args.steam_app)
    except Exception as exc:
        print(f'warn: could not fetch global percentages: {exc}', file=sys.stderr)

    if args.steam_key:
        entries = fetch_steam_schema(args.steam_app, args.steam_key)
        for e in entries:
            e['global_pct'] = pcts.get(e['id'], 0.0)
            e['trigger'] = args.trigger
    else:
        entries = fetch_steam_community_fallback(args.steam_app)
        for e in entries:
            e['trigger'] = args.trigger

    if not entries:
        print(f'ERROR: no achievements returned for Steam App ID {args.steam_app}', file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    header = [
        f'{args.game_name or out_dir.name} ({args.title_id or out_dir.name}) - {len(entries)} achievements',
        f'Global player unlock percentages from Steam (App ID {args.steam_app}); icons in achievements_icons/',
    ]
    tsv_path = out_dir / 'achievements.tsv'
    tsv_path.write_text(format_tsv(entries, header_comments=header), encoding='utf-8', newline='\n')
    n_icons = 0 if args.no_icons else download_icons(entries, out_dir / 'achievements_icons')
    _, errs = validate_catalog(tsv_path, check_icons=not args.no_icons)
    print(f'Wrote {tsv_path} ({len(entries)} achievements, {n_icons} icons downloaded)')
    for err in errs:
        print(f'  WARN: {err}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
