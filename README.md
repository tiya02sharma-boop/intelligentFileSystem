# Intelligent File System

Web file manager (HTML/CSS/JS) backed by a dependency-free C++ server.

## Data structures
| Structure | Role |
|---|---|
| General tree | Directory hierarchy (directories have children, files are leaves) |
| Sorted singly linked list | Each directory's children, always in lexicographic order |
| BST 1 (Name index) | Global name index: exact / prefix / contains / typo-tolerant search and in-order alphabetical traversal |
| BST 2 (Size index) | Global file size index: exact and range queries `[min, max]` with branch pruning; duplicate sizes chained in a singly linked list at each node |

### Backend code map
The C++ logic is split into small headers in `backend/`:

- `fs_types.hpp` defines the shared file and directory nodes.
- `linkedlist.h` declares the linked-list operations; `linkedlist.cpp` implements them.
- `bst.h` declares `NameBST` and `SizeBST` (with `FileListNode`); `bst.cpp` implements exact, prefix, in-order, and range pruning operations.
- `fs.hpp` connects those structures to filesystem operations and benchmarks.
- `server.cpp` exposes the filesystem logic to the website over HTTP.

## Run
**Linux / macOS**
    cd backend
    g++ -O2 -std=c++17 -o ifs server.cpp bst.cpp linkedlist.cpp
    ./ifs 8080 ../frontend
**Windows (MinGW)**
    cd backend
    g++ -O2 -std=c++17 -o ifs.exe server.cpp bst.cpp linkedlist.cpp -lws2_32
    ifs.exe 8080 ../frontend
Open http://localhost:8080

### Work with a real folder
Pass a folder path as the third argument. The app checks the folder every 1.5 seconds while the page is open and redraws the explorer only when its visible file listing changes. Website create, edit, rename, move, and delete actions are written to that folder by the C++ server. Changes made with Finder, File Explorer, or a terminal also appear in the website. Text editing and new-file contents are limited to 1 MB. Symlinks are skipped, and writes stay inside the selected folder. The scan is capped at 20,000 entries and 64 levels deep.

**macOS / Linux**
    ./ifs 8080 ../frontend "/path/to/folder"

**Windows (MinGW)**
    ifs.exe 8080 ../frontend "C:\\path\\to\\folder"

Restart without the folder argument to return to the editable in-memory demo dataset.

## Tests (56 C++ DSA cases + 11 NLP Auto-Categorization cases)
    cd backend && g++ -std=c++17 -o tests tests.cpp bst.cpp linkedlist.cpp && ./tests
    python3 nlp/test_categorization.py

## Intelligent Auto-Categorization (Local NLP + Embeddings)
The system includes a local-only **Smart Categories** engine (`nlp/`) powered by `sentence-transformers` (`all-MiniLM-L6-v2`), `scikit-learn` cosine similarity, and SQLite (`.filesystem-data/ifs_categories.db`), proxied through the C++ server.

- **Virtual categorization by default**: Original files are never moved, renamed, or deleted during categorization.
- **Content extraction**: PDF (`PyMuPDF`), DOCX (`python-docx`), PPTX (`python-pptx`), XLSX (`openpyxl`), CSV (`pandas`), TXT/code, and PNG/JPG (`pytesseract` when `tesseract` is installed).
- **Privacy & security**: Supports **Smart Mode**, **Metadata Only Mode**, and **Restricted Mode**. Screens content locally with Regex + Microsoft Presidio before indexing.
- **Thresholds** (configurable in `nlp/categories_config.json` and SQLite `app_settings`):
  - Similarity `>= 0.65` and margin `>= 0.10` → Auto-categorize
  - Similarity `>= 0.40` (uncertain) → Request user review (top 3 suggestions)
  - Similarity `< 0.40` → Uncategorized

### Run with Auto-Categorization on macOS
```bash
# 1. Install Python dependencies (and optionally Tesseract for image OCR)
pip3 install -r nlp/requirements.txt
brew install tesseract  # optional, for PNG/JPG OCR

# 2. Build the C++ backend
cd backend && g++ -O2 -std=c++17 -o ifs server.cpp bst.cpp linkedlist.cpp && cd ..

# 3. Start both the NLP sidecar (:8001) and C++ server (:8080)
chmod +x start.sh
./start.sh
# Or monitor a local folder:
./start.sh "/path/to/folder"
```

## API
GET  /api/tree · /api/list?path= · /api/resolve?path= · /api/stats?path=
GET  /api/search?q=&mode=exact|prefix|contains
GET  /api/search?q=&mode=fuzzy
GET  /api/search?mode=size_range&min=&max= · /api/search?mode=size_exact&size=
GET  /api/traverse?order=preorder|postorder|levelorder|lexicographic&path=
GET  /api/read?path=
POST /api/create?parent=&name=&type=file|dir&size= · /api/delete?path= · /api/rename?path=&newName= · /api/move?path=&dest= · /api/write?path= (content in form body) · /api/reset

### Typo-tolerant search

Literal word-start matches are shown first. If any exist, approximate matches are omitted to keep short searches focused.
Select **Typo tolerant** in Name Search to find up to eight nearby names. Name starts and word starts after separators or camel-case transitions are checked, so `git` can suggest `.gitignore` and `gti` can suggest it with one edit. One- and two-byte queries match word starts only. Use **Contains** to search anywhere within a name. When an exact, prefix, or contains search has no matches, the page also shows suggestions. Results are ranked using dynamic-programming optimal string alignment distance, counting insertion, deletion, substitution, and adjacent swaps. ASCII letters are compared without case sensitivity. The maximum distance is 1 for queries up to 4 bytes, 2 up to 8 bytes, and 3 thereafter. Typo queries are limited to 255 bytes. The API returns suggestions as nodes with their edit distances and match kinds.

## Complexity (n = nodes, k = children in one directory, d = depth, h = BST height, r = range matches)
| Operation | Time |
|---|---|
| Insert child | O(k) list position + O(h) BST |
| Path search | O(d·k) |
| Exact name search (BST 1) | O(h) average O(log n), worst O(n) |
| Prefix search (BST 1) | O(h + matches) |
| Typo search (BST 1) | O(n·m·l + s log s) worst case, for n keys, query length m, name length l and s matching entries |
| Size range search (BST 2) | O(h + r) with branch pruning |
| Exact size search (BST 2) | O(h + duplicate files in linked list) |
| Delete subtree of m nodes | O(m·h) |
| Rename | O(k + h) |
| Subtree stats / any traversal | O(subtree size) |
Space: O(n). The BST is unbalanced, so sorted input degrades it to O(n).
