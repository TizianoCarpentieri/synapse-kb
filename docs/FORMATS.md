# Format support

| Format | Extracted structure | Limits |
|---|---|---|
| Markdown | ATX H1–H6 outside code fences | Setext/visual headings are plain text |
| DOCX | Styles/outline levels, including inheritance | Normalized lines, not Word pages; no layout/images/notes |
| PDF | Page text with optional pypdf | No OCR; no guaranteed table geometry |
| XLSX | Small sheets: row blocks and formulas; large sheets (`>= 200` rows or `>= 512 KiB`): streamed into `tables.sqlite` with serial-date decoding and sparse coordinate alignment | No formula recalculation or merged-cell reconstruction |
| XLS (legacy 97–2003) | Optional via `xlrd` (`pip install "xlrd==2.0.1"`): same row blocks or streaming into `tables.sqlite` with date decoding | Listed as unavailable when `xlrd` is not installed; no formula recalculation |
| CSV / TSV | Small files: text passages; large files (`>= 200` rows or `>= 512 KiB`) and relational sibling tables: streamed into `tables.sqlite` with verbatim text and shadow numeric/date columns | Leading-zero codes stay text; unparseable cells disclosed in `non_numeric_rows` |
| RTF | Pure-stdlib RTF decoder (strips font/style tables and embedded images, decodes escapes/Unicode) | Embedded images, objects and visual layout excluded |
| EML (email) | Pure-stdlib MIME parser (`Subject`, `From`, `To`, `Cc`, `Date`, `Message-ID`, plain or cleaned HTML body) | Binary/Base64 attachments are listed by filename and type, never indexed as raw bytes |
| Plain text (.txt) | Bounded passages; files `>= 800` words with 0 Markdown headings get conservative `origin = euristica` headings above bounded passages | Heuristic headings are candidates, not verified semantic labels |
| PPTX | Slides and text | No speaker notes, images or chart interpretation |
| HTML / EPUB | Headings / spine order | No external resource loading; scripts/styles excluded |
| ODT | Declared headings | Embedded objects/layout excluded |
| Python | AST classes/functions when parseable | Large/invalid code falls back to text with a warning |
| Other code/text | File and bounded text passages | No claim of language-aware symbol structure |
| Notebook | Cell source | Outputs/attachments excluded |
| Images, audio, video, legacy binaries | Listed as unavailable | No silent conversion |

Every setup must inspect `_atlas/copertura.md` or `status --json`. An index can
be successfully built while particular sources are unavailable. Do not infer
that unextracted content has been read. Headings are preserved from source
structure; they are not verified semantic labels.

The [pypdf extraction documentation](https://pypdf.readthedocs.io/en/stable/user/extract-text.html)
explains text extraction and scan limitations. The package is pinned to the
version used in local checks; it is not presented as the latest release.
