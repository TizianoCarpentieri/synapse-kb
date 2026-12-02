"""Tests for portable workspace launcher resolution and safe SQLite/FTS5 compaction."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from atlas_core.index import build, compact_sqlite, connect
from atlas_core import tables
from atlas_core.view import find, read
from atlas_core.workspace import init_workspace, write_launcher


class PortabilityAndCompactionTests(unittest.TestCase):
    def test_launcher_supports_synapse_kb_dir_and_errors_cleanly_when_missing(self):
        with tempfile.TemporaryDirectory(prefix='atlas_launch_') as tmp:
            root = Path(tmp)
            src = root / 'docs'
            src.mkdir()
            (src / 'guida.md').write_text('# Guida\nToken di verifica PORTABILE-941.\n', encoding='utf-8')
            work = root / 'kb'
            init_workspace(work, source=src)
            build(src, output=work / '_atlas')
            write_launcher(work, BASE / 'atlas.py')

            launcher = work / 'atlas.py'
            env_clean = {k: v for k, v in os.environ.items() if k != 'SYNAPSE_KB_DIR'}

            # 1. Works directly from any working directory without env var.
            res = subprocess.run(
                [sys.executable, str(launcher), 'search', 'PORTABILE-941', '--json'],
                capture_output=True, text=True, encoding='utf-8', cwd=root, env=env_clean,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn('PORTABILE-941', res.stdout)

            # 2. Simulate moving workspace to another PC where the baked-in engine path is gone.
            missing_engine = root / 'nonexistent_engine' / 'atlas.py'
            text = launcher.read_text(encoding='utf-8')
            launcher.write_text(text.replace(repr(str(BASE / 'atlas.py')), repr(str(missing_engine))), encoding='utf-8')

            fail = subprocess.run(
                [sys.executable, str(launcher), 'search', 'PORTABILE-941', '--json'],
                capture_output=True, text=True, encoding='utf-8', cwd=root, env=env_clean,
            )
            self.assertEqual(fail.returncode, 2)
            self.assertIn('SYNAPSE_KB_DIR', fail.stderr)

            # 3. Setting SYNAPSE_KB_DIR (either directory or direct file) restores execution cleanly.
            for override in (str(BASE), str(BASE / 'atlas.py')):
                env_override = dict(env_clean, SYNAPSE_KB_DIR=override)
                ok = subprocess.run(
                    [sys.executable, str(launcher), 'search', 'PORTABILE-941', '--json'],
                    capture_output=True, text=True, encoding='utf-8', cwd=root, env=env_override,
                )
                self.assertEqual(ok.returncode, 0, ok.stderr)
                self.assertIn('PORTABILE-941', ok.stdout)

    def test_atlas_compacts_deleted_fts5_tombstones_and_freelist_without_data_loss(self):
        with tempfile.TemporaryDirectory(prefix='atlas_compact_') as tmp:
            root = Path(tmp)
            src = root / 'docs'
            src.mkdir()
            (src / 'keep.md').write_text('# Regola\nValore superstite COMPACT-773.\n', encoding='utf-8')
            # Generate ~2.2 MiB of high-entropy distinct tokens to inflate FTS5 search_data.
            big_lines = ['# Archivio temporaneo']
            for i in range(18000):
                big_lines.append(f'riga_{i:05d} alfa{i} beta{i * 3} gamma{i * 7} delta{i * 11}')
            big = src / 'huge.md'
            big.write_text('\n'.join(big_lines) + '\n', encoding='utf-8')

            idx = root / '_atlas'
            build(src, output=idx)
            size_before = (idx / 'atlas.sqlite').stat().st_size
            self.assertGreater(size_before, 2 * 1024 * 1024)

            # Remove the huge source and run incremental update.
            big.unlink()
            build(src, output=idx)
            size_after = (idx / 'atlas.sqlite').stat().st_size
            wal_path = idx / 'atlas.sqlite-wal'
            wal_size = wal_path.stat().st_size if wal_path.is_file() else 0

            self.assertLess(size_after, size_before // 4)
            self.assertEqual(wal_size, 0)
            with connect(idx) as db:
                self.assertEqual(db.execute('PRAGMA freelist_count').fetchone()[0], 0)
            self.assertIn('COMPACT-773', read(idx, ['keep.md']))
            hits = find(idx, 'COMPACT-773', as_json=True)['risultati']
            self.assertEqual(len(hits), 1)

            # Clean DB skips vacuum on a subsequent no-op update.
            with connect(idx, write=True) as db:
                stats = compact_sqlite(db, fts_tables=('search', 'search_sections'), did_delete=False, force=False)
            self.assertFalse(stats['optimized'])
            self.assertFalse(stats['vacuumed'])

    def test_prebloated_atlas_is_compacted_even_on_noop_update(self):
        with tempfile.TemporaryDirectory(prefix='atlas_prebloat_') as tmp:
            root = Path(tmp)
            src = root / 'docs'
            src.mkdir()
            (src / 'keep.md').write_text('# Nota\nContenuto vivo PREBLOAT-512.\n', encoding='utf-8')
            idx = root / '_atlas'
            build(src, output=idx)

            # Inject >5 MiB of dead freelist pages into atlas.sqlite to simulate legacy bloat.
            with connect(idx, write=True) as db:
                db.execute('CREATE TABLE _tmp_bloat(blob BLOB)')
                payload = b'x' * (64 * 1024)
                db.executemany('INSERT INTO _tmp_bloat VALUES(?)', [(payload,) for _ in range(90)])
                db.commit()
                db.execute('DROP TABLE _tmp_bloat')
                db.commit()
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                fl_before = db.execute('PRAGMA freelist_count').fetchone()[0]
                self.assertGreater(fl_before, 1000)

            bloated_size = (idx / 'atlas.sqlite').stat().st_size
            self.assertGreater(bloated_size, 5 * 1024 * 1024)

            # Plain no-op update (0 changed sources) must detect >=4 MiB dead freelist and reclaim it.
            build(src, output=idx)
            shrunk_size = (idx / 'atlas.sqlite').stat().st_size
            self.assertLess(shrunk_size, 512 * 1024)
            self.assertIn('PREBLOAT-512', read(idx, ['keep.md']))

    def test_tables_compacts_freelist_after_removing_large_csv(self):
        with tempfile.TemporaryDirectory(prefix='atlas_tabcompact_') as tmp:
            root = Path(tmp)
            src = root / 'docs'
            src.mkdir()
            # Kept tabular CSV (>200 rows so it routes to tables.sqlite via force_tabular).
            kept_rows = ['sku,name,price'] + [f'K{i:04d},articolo superstite {i},{i}.50' for i in range(250)]
            (src / 'kept.csv').write_text('\n'.join(kept_rows) + '\n', encoding='utf-8')
            # Large temporary CSV (~2 MiB).
            big_rows = ['sku,name,desc'] + [
                f'B{i:05d},prodotto_{i},{"descrizione lunga dettagliata " * 8} tok{i}'
                for i in range(8000)
            ]
            big_csv = src / 'big.csv'
            big_csv.write_text('\n'.join(big_rows) + '\n', encoding='utf-8')

            idx = root / '_atlas'
            build(src, output=idx, tabular={'force_tabular': ['*.csv']})
            tab_path = idx / 'tables.sqlite'
            size_before = tab_path.stat().st_size
            self.assertGreater(size_before, 2 * 1024 * 1024)

            big_csv.unlink()
            build(src, output=idx, tabular={'force_tabular': ['*.csv']})
            size_after = tab_path.stat().st_size
            self.assertLess(size_after, size_before // 3)
            with tables.connect_tables(idx) as tdb:
                self.assertEqual(tdb.execute('PRAGMA freelist_count').fetchone()[0], 0)
            res = tables.count_table(idx, 'kept')
            self.assertEqual(res['count'], 250)


if __name__ == '__main__':
    unittest.main()
