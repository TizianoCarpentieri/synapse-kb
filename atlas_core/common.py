from __future__ import annotations

import hashlib
import json
import re
import threading
import unicodedata
from collections import Counter, OrderedDict
from pathlib import Path

from . import __version__ as VERSION
SCHEMA = '1'
PROFILES = {
    'compatto': {'words': 160, 'fanout': 8},
    'bilanciato': {'words': 320, 'fanout': 12},
    'ampio': {'words': 640, 'fanout': 16},
}
DEFAULT_PROFILE = 'compatto'
DEFAULT_BUDGET = 1600
EXTRACTED_STATES = frozenset({'ok', 'vuoto', 'tabular'})
ACCOUNTED_STATES = frozenset({'ok', 'vuoto', 'tabular', 'skipped_twin'})
STOP = set('''a ad al alla alle allo ai agli anche ancora avere avendo che chi ci cio come con cosa da dal dalla dalle dei degli del della delle dello di do dove e ed era essere fa fra gli ha hai hanno ho i il in io la le lei lo loro lui ma mi mio ne nei nel nella nelle nello noi non o ogni per piu poco poi quale quando quanto queste questi questo qui se sei si sia siamo sono su sul sulla sulle tra tu un una uno vi voi the a an and are as at be been being by can could did do does each for from had has have how if in into is it its may more most no not of on or our out over should so some than that their them then there these they this those through to under up use used using was we were what when where which while who will with would you your also all about after before between only other such very much many been also che delle questo questa questi queste degli negli agli essere possono viene vengono modo esempio esempio esempio example examples return none true false def class function var const let public private void int new import from package end elif else print self value values data dati tipo type name nome tutti tutte tutto altra altro altri altre senza sullo dell nell all d l s t il le del della delle'''.split())
GENERIC = set('introduzione conclusione conclusioni sintesi riassunto overview introduction conclusion summary note notes testo text contenuto content indice index untitled'.split())
# Words that say nothing specific in a document collection (graph anchors, table hints).
DOMAIN_GENERIC = STOP | GENERIC | set("document documents file files section sections page pages example examples note notes testo documento documenti sezione capitolo pagina pagine righe esempio informazione informazioni generale procedura procedure prerequisite prerequisites exception exceptions condition conditions conditional rule rules workflow workflows standard scope general prerequisito prerequisiti eccezione eccezioni condizione condizioni vincolo vincoli regola regole ambito verso presso tramite entro oltre sopra sotto contro durante mediante circa fino dopo prima davanti dietro attorno intorno lungo secondo attraverso nonostante malgrado oppure ovvero quindi dunque inoltre invece tuttavia percio pertanto comunque cioe ossia".split())
# Conversational first/second-person fillers stripped ONLY inside `query_words()`
# (never added to STOP / DOMAIN_GENERIC so graph anchors and keywords remain invariant).
QUERY_STOP = frozenset(
    'mia mie miei mio tuo tua tue tuoi suo sua sue suoi nostro nostra nostri nostre vostro vostra vostri vostre '
    'posso puoi puo possiamo potete possono potrei potrebbe potrebbero '
    'devo devi deve dobbiamo dovete devono dovrei dovrebbe dovrebbero '
    'voglio vuoi vuole vogliamo volete vogliono vorrei vorrebbe '
    'fare faccio fai facciamo fate fanno '
    'ho hai ha abbiamo avete hanno '
    'sono sei siamo siete '
    'sapere so sai sa '
    'dimmi dirmi grazie prego buongiorno buonasera salve ciao '
    'mine yours ours theirs want need please tell know thanks hello hi'.split()
)


class AtlasError(Exception):
    pass


# Folder names that usually hold copies of other files (backups, editor history, scratch).
# Workspaces override the list with `snapshot_folders` in atlas.toml; [] turns it off.
SNAPSHOT_FOLDERS = ('backup', 'history', 'tmp')


def snapshot_names(names):
    """Validated, case-folded folder names: whole path components, never patterns."""
    if not isinstance(names, (list, tuple)) or not all(
            isinstance(n, str) and n.strip() and not set(n) & set('/\\*?[]') for n in names):
        raise AtlasError('snapshot_folders: a list of folder names, e.g. ["backup", "history", "tmp"]; [] turns it off.')
    return tuple(sorted({n.strip().casefold() for n in names}))


def in_snapshot_folder(path, names=SNAPSHOT_FOLDERS):
    """True when a folder of the relative path (not the file name) is one of `names`."""
    return any(part.casefold() in names for part in path.split('/')[:-1])


def sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


_SHA_CACHE_MAX = 4096
_SHA_CACHE: OrderedDict[tuple[str, int, int], str] = OrderedDict()
_SHA_CACHE_LOCK = threading.Lock()


def sha_file_cached(path: Path, stat=None) -> str:
    """In-process LRU SHA-256 cache keyed by (resolved path, size, mtime_ns)."""
    st = stat if stat is not None else path.stat()
    key = (str(path.resolve()), st.st_size, st.st_mtime_ns)
    with _SHA_CACHE_LOCK:
        hit = _SHA_CACHE.get(key)
        if hit is not None:
            _SHA_CACHE.move_to_end(key)
            return hit
    digest_hex = sha_file(path)
    with _SHA_CACHE_LOCK:
        _SHA_CACHE[key] = digest_hex
        _SHA_CACHE.move_to_end(key)
        while len(_SHA_CACHE) > _SHA_CACHE_MAX:
            _SHA_CACHE.popitem(last=False)
    return digest_hex


def clear_sha_cache() -> None:
    """Clear the in-process SHA-256 LRU cache."""
    with _SHA_CACHE_LOCK:
        _SHA_CACHE.clear()


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def clean(text: str, limit: int = 110) -> str:
    text = re.sub(r'\s+', ' ', text).strip().replace('|', ' / ')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def words(text: str) -> list[str]:
    return [w.casefold() for w in re.findall(r'[^\W_]+', text, re.UNICODE)]


def terms(text: str) -> list[str]:
    def normalized(w):
        if w.isascii():
            return w
        return ''.join(c for c in unicodedata.normalize('NFKD', w) if not unicodedata.combining(c))
    return [w for w in words(text) if 2 < len(w) < 45 and normalized(w) not in STOP and not w.isdecimal()]


def keywords(text: str, count: int = 3) -> str:
    """Literal lexical cues, not a summary. Input may be a declared sample."""
    # Repeated boilerplate lines cannot multiply their weight in a sample.
    tokens = terms('\n'.join(dict.fromkeys(text.splitlines())))
    counts = Counter(tokens)
    selected = []
    for term, _ in counts.most_common(50):
        if not any(term.startswith(old) or old.startswith(term) for old in selected):
            selected.append(term)
        if len(selected) == count:
            break
    return ' · '.join(selected)


def search_body(text: str) -> str:
    # Keep the original identifiers and make their components searchable as well.
    extra = []
    for token in re.findall(r'\b[A-Za-z][A-Za-z0-9_]{2,100}\b', text):
        split = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|_', ' ', token)
        if split != token:
            extra.append(split)
    extra.extend('atlasexact' + value.casefold().encode('utf-8').hex() for value in special_identifiers(text))
    return text + ('\n' + ' '.join(extra) if extra else '')


SPECIAL_IDENTIFIERS = re.compile(r'(?<!\w)(?:[A-Za-z]\w*(?:\+\+|\#)|[\w.+-]+@[\w.-]+)(?!\w)')


def special_identifiers(text):
    return [m.group(0) for m in SPECIAL_IDENTIFIERS.finditer(text) if len(m.group(0)) <= 120]


def _fold_stop(word: str) -> str:
    low = word.casefold()
    if low.isascii():
        return low
    return ''.join(c for c in unicodedata.normalize('NFKD', low) if not unicodedata.combining(c))


def query_words(text):
    exact = special_identifiers(text)
    for value in exact:
        text = text.replace(value, ' ')
    original = re.findall(r'[^\W_]+', text, re.UNICODE)
    full_stop = STOP | QUERY_STOP
    natural = [w.casefold() for w in original if _fold_stop(w) not in full_stop or (w.isupper() and len(w) > 1)]
    if not natural:
        natural = [w.casefold() for w in original if _fold_stop(w) not in STOP or (w.isupper() and len(w) > 1)] or words(text)
    return list(dict.fromkeys(natural + ['atlasexact' + value.casefold().encode('utf-8').hex() for value in exact]))[:24]


def stem_prefix(word):
    """Conservative inflection stripping (English/Italian) for prefix search.

    Not a linguistic stemmer: it only removes a plural/verbal ending or final
    vowels and never shortens below four letters. Returns the word unchanged
    when nothing is removed.
    """
    if len(word) < 5 or not word.isalpha() or not word.isascii():
        return word
    for suffix in ('ing', 'ies', 'ed', 'es', 's'):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    cut = word
    while len(cut) > 4 and cut[-1] in 'aeiou' and len(word) - len(cut) < 2:
        cut = cut[:-1]
    return cut


def safe_child(root: Path, relative: str) -> Path:
    result = (root / relative).resolve()
    if not result.is_relative_to(root.resolve()):
        raise AtlasError('Riferimento fuori dalla cartella indicizzata: ' + relative)
    return result


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def slug(value: str) -> str:
    value = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode()
    value = re.sub(r'[^a-zA-Z0-9._-]+', '-', value).strip('.-')
    return value[:90] or 'risorsa'
