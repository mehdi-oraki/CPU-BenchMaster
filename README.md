<h1 align="center"><b>LangGraph CPU Agent</b></h1>

# 0. Table of Contents
- **[1. Overview](#1-overview)**
- **[2. Contents](#2-contents)**
- **[3. Prerequisites](#3-prerequisites)**
- **[4. Setup](#4-setup)**
  - **[4.1. Create and activate a virtual environment](#41-create-and-activate-a-virtual-environment)**
  - **[4.2. Install dependencies](#42-install-dependencies)**
- **[5. Run](#5-run)**
- **[6. Notes](#6-notes)**

# 1. Overview
This directory contains a runnable LangGraph-based agent that retrieves local CPU specifications (model, cores, threads, base/boost clocks, caches, and architecture) and prints them in an ASCII DOS-style table.

# 2. Contents
- **requirements.txt**: Python dependencies to run the agent.
- **main.py**: Entry point; defines the LangGraph workflow, nodes, ASCII table output, web scraping of CPU benchmarks, and a pandas comparison table.
- **data/**: Storage for runtime artifacts (e.g., `cache.json`).
- **output/**: Place to export tables or reports if desired.
- **benchmarks_hints.json**: Optional manual score hints merged at runtime.

# 3. Prerequisites
- Python 3.10+
- Internet access to install dependencies

# 4. Setup
## 4.1. Create and activate a virtual environment
```bash
python -m venv .venv
".venv\\Scripts\\activate"  # Windows PowerShell
# or on Linux/macOS
source .venv/bin/activate
```

## 4.2. Install dependencies
```bash
pip install -r cpu_agent/requirements.txt
```

# 5. Run
```bash
python cpu_agent/main.py
```

# 6. Notes
- The agent uses `psutil` where available and falls back to platform-specific commands or files when needed to maximize compatibility across Windows, Linux, and macOS.
- Output uses only plain ASCII characters ("ancient DOS" style): `+`, `-`, `|`.
- Additional nodes perform light scraping of reputable benchmark sources (PassMark, CPU market share) using `requests` and `BeautifulSoup` with a user-agent header and basic robots.txt respect. A pandas comparison table is printed for the user's CPU vs. five recent, in-demand CPUs (latest releases within ~12–18 months, 2025+ when available).
- Fallback sources include UserBenchmark and CPU-Monkey (Cinebench R23 Single/Multi). If a site blocks automated access, you can optionally provide manual hints in `cpu_agent/benchmarks_hints.json`, which the script will merge to fill missing scores.


