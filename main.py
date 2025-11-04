from __future__ import annotations

import json
import platform
import subprocess
import sys
from dataclasses import dataclass, asdict
from typing import Any, Dict
from pathlib import Path

import psutil
from langgraph.graph import StateGraph, START, END
import requests
from bs4 import BeautifulSoup
import pandas as pd
import re


# ---------------------------
# State definition
# ---------------------------
@dataclass
class State:
    local_cpu_specs: Dict[str, Any]


# ---------------------------
# Platform helpers
# ---------------------------
def _safe_run(cmd: list[str]) -> str:
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
        )
        return (completed.stdout or "").strip()
    except Exception:
        return ""


def _get_windows_cpu_info() -> Dict[str, Any]:
    specs: Dict[str, Any] = {}
    # Model/brand
    name = _safe_run(["wmic", "cpu", "get", "Name", "/value"]).strip()
    if name and "=" in name:
        specs["model_name"] = name.split("=", 1)[1].strip()
    if not specs.get("model_name"):
        # PowerShell fallback (Windows 10+)
        ps_name = _safe_run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name"])
        if ps_name:
            specs["model_name"] = ps_name.strip()
    # Caches (KB)
    l2 = _safe_run(["wmic", "cpu", "get", "L2CacheSize", "/value"]).strip()
    l3 = _safe_run(["wmic", "cpu", "get", "L3CacheSize", "/value"]).strip()
    if l2 and "=" in l2:
        try:
            specs["l2_cache_kb"] = int(l2.split("=", 1)[1].strip())
        except Exception:
            pass
    if l3 and "=" in l3:
        try:
            specs["l3_cache_kb"] = int(l3.split("=", 1)[1].strip())
        except Exception:
            pass
    return specs


def _get_linux_cpu_info() -> Dict[str, Any]:
    specs: Dict[str, Any] = {}
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as f:
            cpuinfo = f.read()
        # Model name
        for line in cpuinfo.splitlines():
            if line.lower().startswith("model name") and ":" in line:
                specs["model_name"] = line.split(":", 1)[1].strip()
                break
        # Cache size (per core, KB)
        for line in cpuinfo.splitlines():
            if line.lower().startswith("cache size") and ":" in line:
                value = line.split(":", 1)[1].strip().split()[0]
                try:
                    specs["l2_cache_kb"] = int(value)
                except Exception:
                    pass
                break
    except Exception:
        pass
    # lscpu fallback for model and architecture/clocks
    try:
        lscpu_out = _safe_run(["bash", "-lc", "lscpu"]) or ""
        if lscpu_out:
            for line in lscpu_out.splitlines():
                if ":" not in line:
                    continue
                k, v = [p.strip() for p in line.split(":", 1)]
                if k.lower() == "model name" and v:
                    specs.setdefault("model_name", v)
                if k.lower() == "architecture" and v:
                    specs.setdefault("architecture", v)
                if k.lower() == "cpu(s)" and v.isdigit():
                    specs.setdefault("logical_threads", int(v))
                if k.lower() == "core(s) per socket" and v.isdigit():
                    # Best effort, may need sockets count
                    specs.setdefault("physical_cores", int(v))
                if k.lower() == "cpu max mhz":
                    try:
                        specs.setdefault("boost_clock_mhz", int(float(v)))
                    except Exception:
                        pass
                if k.lower() == "cpu min mhz":
                    try:
                        specs.setdefault("base_clock_mhz", int(float(v)))
                    except Exception:
                        pass
    except Exception:
        pass
    # Try sysfs for L3
    l3 = _safe_run(["bash", "-lc", "cat /sys/devices/system/cpu/cpu0/cache/index3/size 2>/dev/null"])
    if l3:
        # e.g., "8192K"
        num = ''.join(ch for ch in l3 if ch.isdigit())
        try:
            specs["l3_cache_kb"] = int(num)
        except Exception:
            pass
    return specs


def _get_macos_cpu_info() -> Dict[str, Any]:
    specs: Dict[str, Any] = {}
    brand = _safe_run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
    if brand:
        specs["model_name"] = brand
    # caches (bytes)
    for key, label in (
        ("hw.l2cachesize", "l2_cache_kb"),
        ("hw.l3cachesize", "l3_cache_kb"),
    ):
        val = _safe_run(["sysctl", "-n", key]).strip()
        try:
            if val:
                kb = int(val) // 1024
                specs[label] = kb
        except Exception:
            pass
    return specs


def _gather_cpu_specs() -> Dict[str, Any]:
    specs: Dict[str, Any] = {}

    # psutil basic info
    try:
        logical = psutil.cpu_count(logical=True) or 0
        physical = psutil.cpu_count(logical=False) or 0
        specs["logical_threads"] = logical
        specs["physical_cores"] = physical
    except Exception:
        specs["logical_threads"] = None
        specs["physical_cores"] = None

    try:
        freq = psutil.cpu_freq()  # returns (current, min, max) MHz
        if freq:
            # Interpret min as base and max as boost when available
            if freq.min and freq.min > 0:
                specs["base_clock_mhz"] = int(freq.min)
            if freq.max and freq.max > 0:
                specs["boost_clock_mhz"] = int(freq.max)
            specs["current_clock_mhz"] = int(freq.current) if freq.current else None
    except Exception:
        pass

    # Try psutil.cpu_info() if available in this psutil build
    try:
        cpu_info_fn = getattr(psutil, "cpu_info", None)
        if callable(cpu_info_fn):
            info = cpu_info_fn()
            # best effort mapping
            model = getattr(info, "brand_raw", None) or getattr(info, "brand", None)
            if model:
                specs["model_name"] = str(model)
            arch = getattr(info, "arch", None) or platform.machine()
            if arch:
                specs["architecture"] = str(arch)
    except Exception:
        pass

    # Cross-platform fallbacks for model/brand and caches
    system = platform.system().lower()
    try:
        if system == "windows":
            specs.update({k: v for k, v in _get_windows_cpu_info().items() if v})
        elif system == "linux":
            specs.update({k: v for k, v in _get_linux_cpu_info().items() if v})
        elif system == "darwin":
            specs.update({k: v for k, v in _get_macos_cpu_info().items() if v})
    except Exception:
        pass

    # Generic fallbacks
    specs.setdefault("model_name", platform.processor() or None)
    specs.setdefault("architecture", platform.machine() or None)

    return specs


# ---------------------------
# Node implementation
# ---------------------------
def get_local_cpu(state: dict) -> dict:
    specs = _gather_cpu_specs()
    user_model = (specs.get("model_name") or "").strip()
    return {
        **(state or {}),
        "local_cpu_specs": specs,
        "user_cpu_model": user_model,
        "selected_cpus": state.get("selected_cpus", []),
        "benchmarks": state.get("benchmarks", {}),
    }


# ---------------------------
# Web scraping helpers
# ---------------------------
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}

# Resolve files relative to this script directory for robustness
BASE_DIR = Path(__file__).resolve().parent


def _http_get(url: str, params: dict | None = None, timeout: int = 20) -> requests.Response:
    return requests.get(url, params=params, headers=_HEADERS, timeout=timeout)
def _normalize_cpu_query(name: str) -> list[str]:
    """Generate likely search keys for PassMark from a raw CPU model string."""
    if not name:
        return []
    original = name
    # Strip trademarks and extra words
    s = re.sub(r"\b(TM|®|\(TM\)|\(R\))\b", "", original, flags=re.I)
    s = re.sub(r"\bGen(eration)?\b", "", s, flags=re.I)
    s = re.sub(r"\bIntel\b|\bCore\b|\bProcessor\b|\bCPU\b|\bwith\b|\bMobile\b", "", s, flags=re.I)
    s = re.sub(r"\bAMD\b|\bRyzen\b|\bThreadripper\b|\bPRO\b", "", s, flags=re.I)
    s = re.sub(r"\bApple\b|\bM\s*(\d+\w?)\b", r"M\1", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()

    tokens = [original.strip(), s]
    # Extract canonical Intel pattern like i7-13650HX
    m = re.search(r"\b(i[3579])-?(\d{4,5})([A-Z]{0,3})\b", original, flags=re.I)
    if m:
        canon = f"{m.group(1).lower()}-{m.group(2)}{m.group(3).upper()}".replace("i", "Intel Core i", 1)
        tokens.append(canon)
        tokens.append(canon.replace("Intel Core ", ""))
    # AMD pattern like Ryzen 9 7950X
    m = re.search(r"\b(Ryzen)\s*(\d)\s*(\d{4,5})([A-Z]{0,2})\b", original, flags=re.I)
    if m:
        canon = f"AMD Ryzen {m.group(2)} {m.group(3)}{m.group(4).upper()}".strip()
        tokens.append(canon)
    # Apple M-series like M3/M4
    m = re.search(r"\bM(\d\w?)\b", original, flags=re.I)
    if m:
        tokens.append(f"Apple M{m.group(1).upper()}")

    # Deduplicate while preserving order
    seen = set()
    out = []
    for t in tokens:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def _parse_market_share() -> list[tuple[str, float]]:
    """Return list of (CPU name, market_share_percent) from PassMark market share page."""
    url = "https://www.cpubenchmark.net/market_share.html"
    try:
        r = _http_get(url)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        rows: list[tuple[str, float]] = []
        # Try generic table parsing
        for table in soup.find_all("table"):
            for tr in table.find_all("tr"):
                tds = tr.find_all(["td", "th"])
                if len(tds) >= 2:
                    name = tds[0].get_text(strip=True)
                    share_txt = tds[1].get_text(strip=True).replace("%", "")
                    try:
                        share = float(share_txt)
                    except Exception:
                        continue
                    if name and share >= 0:
                        rows.append((name, share))
        # Fallback: look for script rows 'data.addRow([...])'
        if not rows:
            for script in soup.find_all("script"):
                text = script.string or ""
                if "addRow" in text:
                    for line in text.splitlines():
                        if "addRow([" in line and "]);" in line:
                            try:
                                inside = line.split("addRow(", 1)[1].split(")", 1)[0]
                                parts = inside.strip("[] ").split(",")
                                label = parts[0].strip().strip("'\"")
                                share = float(parts[1])
                                rows.append((label, share))
                            except Exception:
                                pass
        # Deduplicate and sort by share desc
        uniq: dict[str, float] = {}
        for name, share in rows:
            if name not in uniq or share > uniq[name]:
                uniq[name] = share
        return sorted(uniq.items(), key=lambda x: x[1], reverse=True)
    except Exception:
        return []


def _passmark_find_detail_url(cpu_name: str) -> str | None:
    search_url = "https://www.cpubenchmark.net/cpu_list.php"
    queries = _normalize_cpu_query(cpu_name)
    if not queries:
        queries = [cpu_name]
    # Try multiple query variants across endpoints
    for q in queries:
        try:
            r = _http_get(search_url, params={"search": q})
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "lxml")
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "cpu.php?cpu=" in href:
                    if not href.startswith("http"):
                        href = "https://www.cpubenchmark.net/" + href.lstrip("/")
                    return href
        except Exception:
            pass
        # Alternate site search
        try:
            r = _http_get("https://www.cpubenchmark.net/search.php", params={"st": q})
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "lxml")
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "cpu.php?cpu=" in href:
                    if not href.startswith("http"):
                        href = "https://www.cpubenchmark.net/" + href.lstrip("/")
                    return href
        except Exception:
            pass
    return None


def _normalize_for_match(name: str) -> str:
    s = name.lower()
    s = re.sub(r"\b(tm|®|\(tm\)|\(r\))\b", "", s)
    s = s.replace("intel", "").replace("core", "").replace("processor", "")
    s = s.replace("amd", "").replace("ryzen", "").replace("threadripper", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


_PASSMARK_LIST_CACHE: dict[str, dict] | None = None


def _load_passmark_cpu_list() -> dict[str, dict]:
    global _PASSMARK_LIST_CACHE
    if _PASSMARK_LIST_CACHE is not None:
        return _PASSMARK_LIST_CACHE
    url = "https://www.cpubenchmark.net/cpu_list.php"
    result: dict[str, dict] = {}
    try:
        r = _http_get(url)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "cpu.php?cpu=" in href:
                name = a.get_text(strip=True)
                row = a.find_parent("tr")
                score = None
                if row:
                    tds = row.find_all("td")
                    # Heuristic: score is likely in last/second last td
                    for td in reversed(tds):
                        txt = td.get_text(strip=True).replace(",", "")
                        if txt.isdigit():
                            score = int(txt)
                            break
                full_url = href
                if not full_url.startswith("http"):
                    full_url = "https://www.cpubenchmark.net/" + full_url.lstrip("/")
                result[name] = {"url": full_url, "cpu_mark": score}
        _PASSMARK_LIST_CACHE = result
    except Exception:
        _PASSMARK_LIST_CACHE = {}
    return _PASSMARK_LIST_CACHE


def _passmark_lookup_by_list(name: str) -> dict | None:
    listing = _load_passmark_cpu_list()
    if not listing:
        return None
    target = _normalize_for_match(name)
    # Exact name key
    if name in listing:
        return listing[name]
    # Best simple containment match
    best = None
    best_len = 0
    for n, info in listing.items():
        nn = _normalize_for_match(n)
        if target and target in nn or nn in target:
            l = len(nn)
            if l > best_len:
                best = {**info, "name": n}
                best_len = l
    return best


def _parse_passmark_details(detail_url: str) -> Dict[str, Any]:
    details: Dict[str, Any] = {}
    try:
        r = _http_get(detail_url)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        # Headline name
        title = soup.find(["h1", "h2"]) or soup.find("title")
        if title:
            details["cpu_model"] = title.get_text(strip=True)
        # Extract key/value rows
        def extract_label(label: str) -> str | None:
            el = soup.find(string=lambda s: isinstance(s, str) and label in s)
            if el:
                # Try parent row
                row = el.find_parent("tr")
                if row:
                    tds = row.find_all("td")
                    if len(tds) >= 2:
                        return tds[1].get_text(strip=True)
                # Or next sibling
                nxt = el.parent.find_next_sibling()
                if nxt:
                    return nxt.get_text(strip=True)
            return None

        details["release_date"] = extract_label("Release Date") or ""
        details["tdp_watts"] = extract_label("TDP") or ""
        details["clock_speed"] = extract_label("Clockspeed") or extract_label("Clock Speed") or ""
        details["cores"] = extract_label("# of Cores") or ""
        # Scores
        score_labels = {
            "cpu_mark": ["Average CPU Mark", "CPU Mark"],
            "single_thread": ["Single Thread Rating", "Single Thread"],
        }
        for key, labels in score_labels.items():
            val = None
            for lbl in labels:
                el = soup.find(string=lambda s: isinstance(s, str) and lbl in s)
                if el:
                    # Try number in same container
                    container = el.parent
                    txt = container.get_text(" ", strip=True)
                    # Extract last number
                    import re
                    m = re.search(r"(\d[\d,]*)$", txt)
                    if m:
                        val = m.group(1).replace(",", "")
                        break
            if val:
                try:
                    details[key] = int(val)
                except Exception:
                    details[key] = None
            else:
                details[key] = None
        # Price (if present)
        price = extract_label("Price") or extract_label("Amazon Price") or ""
        details["price"] = price
    except Exception:
        pass
    return details


def identify_top_cpus(state: dict) -> dict:
    rows = _parse_market_share()
    selected: list[str] = []
    # Iterate by market share, keep those with release year >= 2025; fallback to 2024 if needed
    for min_year in (2025, 2024):
        selected.clear()
        for name, _share in rows:
            url = _passmark_find_detail_url(name)
            if not url:
                continue
            details = _parse_passmark_details(url)
            rd = (details.get("release_date") or "").strip()
            year = None
            try:
                if rd:
                    year = int([p for p in rd.split() if p.isdigit()][-1])
            except Exception:
                year = None
            if year and year >= min_year:
                selected.append(name)
            if len(selected) >= 5:
                break
        if len(selected) >= 5:
            break
    # Hard fallback if scraping fails: curated recent/popular models (2024-2025+)
    if not selected:
        selected = [
            "Intel Core i9-14900K",
            "Intel Core Ultra 9 285K",
            "AMD Ryzen 9 9950X",
            "AMD Ryzen 7 9700X",
            "Apple M4",
        ]
    return {**(state or {}), "selected_cpus": selected}


def fetch_benchmarks(state: dict) -> dict:
    cache: Dict[str, Any] = state.get("benchmarks", {}) or {}
    names = list(state.get("selected_cpus", []) or [])
    user_name = (state.get("user_cpu_model") or "").strip()
    if user_name:
        names = [user_name] + [n for n in names if n != user_name]

    for name in names:
        if name in cache:
            continue
        # First try direct search
        url = _passmark_find_detail_url(name)
        if not url:
            # Fallback to list lookup
            list_info = _passmark_lookup_by_list(name)
            if list_info:
                url = list_info.get("url")
                details = {k: v for k, v in list_info.items() if k != "url"}
            else:
                cache[name] = {"error": "detail_url_not_found"}
                continue
        else:
            details = {}
        # Enrich from detail page when URL exists
        page_details = _parse_passmark_details(url)
        details.update({k: v for k, v in page_details.items() if v not in (None, "")})
        details["source_url"] = url
        # UserBenchmark fallback if PassMark scores missing
        if details.get("cpu_mark") in (None, "") or details.get("single_thread") in (None, ""):
            ub_url = _ub_search(name)
            if ub_url:
                ub = _ub_parse_detail(ub_url)
                if ub:
                    details.update({k: v for k, v in ub.items() if v not in (None, "")})
                    details["ub_source_url"] = ub_url
        # Cinebench R23 fallback via CPU-Monkey
        if details.get("cinebench_r23_multi") in (None, "") or details.get("cinebench_r23_single") in (None, ""):
            cm_url = _cpumonkey_search(name)
            if cm_url:
                cm = _cpumonkey_parse_detail(cm_url)
                if cm:
                    details.update({k: v for k, v in cm.items() if v not in (None, "")})
                    details["cinebench_source_url"] = cm_url
        cache[name] = details

    # Optional: persist cache to file under data/
    try:
        data_dir = BASE_DIR / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        with open(str(data_dir / "cache.json"), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    # Merge user-provided hints if available
    try:
        hints_path = BASE_DIR / "benchmarks_hints.json"
        with open(str(hints_path), "r", encoding="utf-8") as f:
            hints = json.load(f)
        if isinstance(hints, dict):
            # Build normalized hint map
            hint_norm_map: Dict[str, Dict[str, Any]] = {}
            for hk, hv in hints.items():
                if isinstance(hv, dict):
                    hint_norm_map[_normalize_for_match(hk)] = hv

            # Apply hints to all known names (selected + user)
            target_names = set(cache.keys()) | set(names)
            for name in target_names:
                norm = _normalize_for_match(name)
                hv = hint_norm_map.get(norm)
                if hv is None:
                    # try containment match
                    for kn, kv in hint_norm_map.items():
                        if norm and (norm in kn or kn in norm):
                            hv = kv
                            break
                if hv is None:
                    continue
                entry = cache.get(name, {})
                for field in ("cpu_mark", "single_thread", "release_date", "tdp_watts", "clock_speed", "price"):
                    if entry.get(field) in (None, "") and hv.get(field) not in (None, ""):
                        entry[field] = hv.get(field)
                cache[name] = entry
    except Exception:
        pass
    return {**(state or {}), "benchmarks": cache}


# ---------------------------
# UserBenchmark fallback
# ---------------------------
def _ub_search(name: str) -> str | None:
    try:
        r = _http_get("https://cpu.userbenchmark.com/Search", params={"searchTerm": name})
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("/SpeedTest/") or href.startswith("/Compare/"):
                return "https://cpu.userbenchmark.com" + href
    except Exception:
        return None
    return None


def _ub_parse_detail(url: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        r = _http_get(url)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        title = soup.find("h1") or soup.find("title")
        if title:
            out["cpu_model"] = title.get_text(strip=True)
        # Average Bench
        bench = None
        el = soup.find(string=re.compile(r"Average Bench", re.I))
        if el:
            txt = el.parent.get_text(" ", strip=True)
            m = re.search(r"(\d+\.?\d*)%", txt)
            if m:
                bench = float(m.group(1))
        out["ub_average_bench"] = bench
        # Single Core speed
        single = None
        el = soup.find(string=re.compile(r"Single Core|Single-Core", re.I))
        if el:
            txt = el.parent.get_text(" ", strip=True)
            m = re.search(r"(\d+\.?\d*)%", txt)
            if m:
                single = float(m.group(1))
        out["ub_single_core"] = single
    except Exception:
        pass
    return out

# ---------------------------
# Cinebench R23 fallback via CPU-Monkey
# ---------------------------
def _cpumonkey_search(name: str) -> str | None:
    try:
        r = _http_get("https://www.cpu-monkey.com/en/search", params={"q": name})
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        # The first link to a CPU detail page typically matches /en/cpu-...
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/en/cpu-" in href:
                if href.startswith("/"):
                    return "https://www.cpu-monkey.com" + href
                return href
    except Exception:
        return None
    return None


def _cpumonkey_parse_detail(url: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        r = _http_get(url)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        title = soup.find("h1")
        if title:
            out["cpu_model"] = title.get_text(strip=True)
        # Look for Cinebench R23 tables/rows
        text = soup.get_text("\n", strip=True)
        # Heuristic extraction for Cinebench R23 Single/Multi
        m_single = re.search(r"Cinebench\s*R23\s*\(Single\).*?(\d+[\d,]*)\s*pts", text, flags=re.I | re.S)
        if m_single:
            try:
                out["cinebench_r23_single"] = int(m_single.group(1).replace(",", ""))
            except Exception:
                pass
        m_multi = re.search(r"Cinebench\s*R23\s*\(Multi\).*?(\d+[\d,]*)\s*pts", text, flags=re.I | re.S)
        if m_multi:
            try:
                out["cinebench_r23_multi"] = int(m_multi.group(1).replace(",", ""))
            except Exception:
                pass
    except Exception:
        pass
    return out
def compare_and_output(state: dict) -> dict:
    user_name = state.get("user_cpu_model") or ""
    selected = state.get("selected_cpus", []) or []
    bm: Dict[str, Any] = state.get("benchmarks", {}) or {}

    records: list[Dict[str, Any]] = []
    # Build rows for selected CPUs
    all_names = ([user_name] if user_name else []) + [n for n in selected if n != user_name]
    for name in all_names:
        d = bm.get(name, {}) or {}
        rec = {
            "CPU Model": name or d.get("cpu_model") or name,
            "Release Date": d.get("release_date") or "",
            "Cores/Threads": d.get("cores") or "",
            "Clock (Base/Boost)": d.get("clock_speed") or "",
            "TDP": d.get("tdp_watts") or "",
            "PassMark Single": d.get("single_thread"),
            "PassMark Multi": d.get("cpu_mark"),
            "UB Single (%)": d.get("ub_single_core"),
            "UB Avg Bench (%)": d.get("ub_average_bench"),
            "CB R23 Single": d.get("cinebench_r23_single"),
            "CB R23 Multi": d.get("cinebench_r23_multi"),
            "Price": d.get("price") or "",
        }
        records.append(rec)

    df = pd.DataFrame.from_records(records) if records else pd.DataFrame(columns=[
        "CPU Model","Release Date","Cores/Threads","Clock (Base/Boost)","TDP","PassMark Single","PassMark Multi","Price"
    ])
    # Compute deltas vs user based on PassMark Multi
    try:
        user_row = df.iloc[0]
        base = float(user_row.get("PassMark Multi") or 0)
        if base and base > 0:
            def pct(v):
                try:
                    v = float(v)
                    return round((v - base) / base * 100, 1)
                except Exception:
                    return None
            df["vs. User (CPU Mark %)"] = df["PassMark Multi"].apply(pct)
            df["vs. User (Single %)"] = df["PassMark Single"].apply(lambda v: round(((float(v) - float(user_row.get("PassMark Single") or 0)) / float(user_row.get("PassMark Single") or 1)) * 100, 1) if (v and user_row.get("PassMark Single")) else None)
        else:
            # Fallback: compare by UB Avg Bench if PassMark unavailable
            base_ub = float(user_row.get("UB Avg Bench (%)") or 0)
            if base_ub and base_ub > 0:
                def pct_ub(v):
                    try:
                        v = float(v)
                        return round((v - base_ub) / base_ub * 100, 1)
                    except Exception:
                        return None
                df["vs. User (UB Avg %)"] = df["UB Avg Bench (%)"].apply(pct_ub)
            # Next fallback: Cinebench R23 Multi
            base_cb = float(user_row.get("CB R23 Multi") or 0)
            if (not base_ub or base_ub == 0) and base_cb and base_cb > 0:
                def pct_cb(v):
                    try:
                        v = float(v)
                        return round((v - base_cb) / base_cb * 100, 1)
                    except Exception:
                        return None
                df["vs. User (CB R23 %)"] = df["CB R23 Multi"].apply(pct_cb)
    except Exception:
        pass

    # Print markdown-like table
    with pd.option_context('display.max_rows', None, 'display.max_colwidth', 80):
        print("\nComparison (PassMark):")
        if len(df) == 0:
            print("No benchmark data available (network or parsing may have failed).")
        else:
            print(df.to_string(index=False))

    return {**(state or {}), "comparison": df.to_dict(orient="records")}

# ---------------------------
# ASCII Table (DOS style) renderer
# ---------------------------
def _format_kb(value: Any) -> str:
    try:
        if value is None:
            return "-"
        n = int(value)
        if n <= 0:
            return "-"
        if n >= 1024:
            return f"{n/1024:.1f} MB"
        return f"{n} KB"
    except Exception:
        return "-"


def render_ascii_table(specs: Dict[str, Any]) -> str:
    rows = [
        ("Model", specs.get("model_name") or "-"),
        ("Architecture", specs.get("architecture") or "-"),
        ("Physical Cores", str(specs.get("physical_cores", "-"))),
        ("Logical Threads", str(specs.get("logical_threads", "-"))),
        ("Base Clock", f"{specs.get('base_clock_mhz', '-') } MHz" if specs.get("base_clock_mhz") else "-"),
        ("Boost Clock", f"{specs.get('boost_clock_mhz', '-') } MHz" if specs.get("boost_clock_mhz") else "-"),
        ("Current Clock", f"{specs.get('current_clock_mhz', '-') } MHz" if specs.get("current_clock_mhz") else "-"),
        ("L2 Cache", _format_kb(specs.get("l2_cache_kb"))),
        ("L3 Cache", _format_kb(specs.get("l3_cache_kb"))),
    ]

    # Compute column widths
    key_width = max(len(k) for k, _ in rows)
    val_width = max(len(str(v)) for _, v in rows)
    total_width = key_width + val_width + 5  # borders and spacing

    # Build table
    hline = "+" + ("-" * (total_width - 2)) + "+"
    lines = [hline]
    title = " CPU SPECIFICATIONS "
    title_pad = max(0, total_width - 2 - len(title))
    left_pad = title_pad // 2
    right_pad = title_pad - left_pad
    lines.append("|" + (" " * left_pad) + title + (" " * right_pad) + "|")
    lines.append(hline)
    for k, v in rows:
        lines.append(f"| {k.ljust(key_width)} | {str(v).ljust(val_width)} |")
    lines.append(hline)
    return "\n".join(lines)


# ---------------------------
# Build and run graph
# ---------------------------
def build_graph():
    graph = StateGraph(dict)
    graph.add_node("get_local_cpu", get_local_cpu)
    graph.add_node("identify_top_cpus", identify_top_cpus)
    graph.add_node("fetch_benchmarks", fetch_benchmarks)
    graph.add_node("compare_and_output", compare_and_output)
    graph.add_edge(START, "get_local_cpu")
    graph.add_edge("get_local_cpu", "identify_top_cpus")
    graph.add_edge("identify_top_cpus", "fetch_benchmarks")
    graph.add_edge("fetch_benchmarks", "compare_and_output")
    graph.add_edge("compare_and_output", END)
    return graph.compile()

def main() -> None:
    app = build_graph()
    # Start with empty state
    initial = {"local_cpu_specs": {}}
    # Stream to capture early state after get_local_cpu
    try:
        first_state = None
        for event in app.stream(initial):
            # event is a dict like {node_name: state}
            if "get_local_cpu" in event and first_state is None:
                first_state = event["get_local_cpu"]
        final_state = event.get("__root__", first_state) if isinstance(event, dict) else (first_state or {})
    except Exception:
        final_state = app.invoke(initial)
    # Print user's CPU specs table first (fallback to direct gather if missing)
    specs = final_state.get("local_cpu_specs") if isinstance(final_state, dict) else None
    if not specs:
        specs = _gather_cpu_specs()
    table = render_ascii_table(specs or {})
    print(table)

if __name__ == "__main__":
    main()


