# YouTube-Scroller

A self-hosted YouTube video explorer built with **Python, FastAPI, HTML, CSS and JavaScript**. Run the Python script on your own computer and use the interface in your local browser.

Browse search results in an adaptive masonry layout, filter videos by several criteria, adjust the mix of Shorts and regular videos, and explore related subjects in a weighted 2D topic map.

Disclosure: generative artificial intelligence has been used to program the actual application, as well as to edit this README file.

> **Status:** 🟡 Experimental, single-file local application. The interface and local FastAPI homepage have been smoke-tested, but live YouTube responses and all browser interactions have not been comprehensively tested. The checklists below describe features present in the code; a checked item does not mean it has passed a full integration test.

![Commits Badge](https://img.shields.io/badge/commits-21-blue) ![Lines Badge](https://img.shields.io/badge/lines-2.5k-red)

---

## Table of contents

- [Features](#features)
  - [Search and browsing](#search-and-browsing)
  - [Filters](#filters)
  - [Topic discovery](#topic-discovery)
  - [Dashboard and preferences](#dashboard-and-preferences)
- [Screenshots](#screenshots)
  - [Main interface](#main-interface)
  - [Topic discovery map](#topic-discovery-map)
  - [Search results and filters](#search-results-and-filters)
- [Requirements and tested versions](#requirements-and-tested-versions)
  - [Browser support](#browser-support)
  - [YouTube client identifiers](#youtube-client-identifiers)
- [Installation](#installation)
- [Configuration](#configuration)
  - [Search and fetch settings](#search-and-fetch-settings)
  - [Topic-map settings](#topic-map-settings)
  - [Server settings](#server-settings)
  - [AI-content filtering](#ai-content-filtering)
- [How the topic map works](#how-the-topic-map-works)
  - [Data collection](#data-collection)
  - [Positioning and interpretation](#positioning-and-interpretation)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [Postmortem](#postmortem)
- [License](#license)

---

<a id="features"></a>
## ✨ Features

<a id="search-and-browsing"></a>
### 🔎 Search and browsing

- [x] Search YouTube videos from a local web interface.
- [x] Optional `TOPIC_TAGS` configuration to add terms to every search.
- [x] Infinite scrolling with automatic loading as you approach the bottom of the page.
- [x] Adaptive masonry layout that recalculates when the window is resized or browser zoom changes.
- [x] Video thumbnails and titles open the corresponding YouTube page in a new tab.
- [x] YouTube favicon in the browser tab.

<a id="filters"></a>
### 🎛️ Filters

- [x] Include or exclude Shorts and traditional videos independently.
- [x] Adjust the proportion of Shorts versus traditional videos with a mix slider.
- [x] Set a minimum and maximum duration (up to 120 minutes; the upper end means no limit).
- [x] Filter by upload year, from 2005 to the current year.
- [x] Set minimum view, subscriber and like counts.
- [x] **Hide AI slop:** exclude videos whose titles or channel names match configurable AI-related keywords.
- [x] Combine filters; the backend continues scanning result pages to find matching videos. This may struggle to retrieve older videos. A workaround is to set the upload year to `2005` when searching for older content.

<a id="topic-discovery"></a>
### 🗺️ Topic discovery

- [x] Open or hide the **Subtopics** dock without taking space from the video grid when closed.
- [x] Scan a configurable sample of YouTube search-result pages (three pages by default).
- [x] Extract words and adjacent two-word phrases from video titles.
- [x] Count terms across distinct video titles and remove common stopwords and words already in the search query.
- [x] Position frequently occurring topics nearer the centre and less frequent topics toward the edge.
- [x] Use title co-occurrence patterns and multidimensional scaling (MDS) to place related topics in similar directions.
- [x] Draw links between selected co-occurring topics.
- [x] Show occurrence counts and make topic labels clickable to refine the search.
- [x] Resize the dock by dragging its divider; use the arrow keys for keyboard resizing and double-click to restore its default width.
- [x] Save the preferred dock width in browser local storage.

**How to read the map:** the centre represents higher title frequency; the outer rings represent less frequent or niche terms. The horizontal and vertical axes are mathematical dimensions derived from co-occurrence patterns. They are not predefined categories such as *gameplay*, *lore* or *reviews*.

<a id="dashboard-and-preferences"></a>
### 📊 Dashboard and preferences

- [x] Show matched and scanned video counts, match rate, format mix, known-duration rate, lookup results and fetch time.
- [x] Display a histogram of matched videos by publication year.
- [x] Choose a background colour.
- [x] Save the background colour in browser local storage.
- [x] Cache some video-detail lookups in memory while the server is running.

---

<a id="screenshots"></a>
## 📸 Screenshots

<a id="main-interface"></a>
### Main interface

<p align="center">
  <a href="https://github.com/user-attachments/assets/66d6dc37-718e-47a6-854b-07f876694cb1">
    <img src="https://github.com/user-attachments/assets/66d6dc37-718e-47a6-854b-07f876694cb1" width="100%" alt="YouTube-Scroller main interface" />
  </a>
</p>

<p align="center">
  <em>The main interface, featuring search, format filters, engagement metrics, publication years and background colour settings.</em>
</p>

<a id="topic-discovery-map"></a>
### Topic discovery map

<p align="center">
  <a href="https://github.com/user-attachments/assets/08fb3be2-ebad-4627-9148-f70cd65a0a09">
    <img src="https://github.com/user-attachments/assets/08fb3be2-ebad-4627-9148-f70cd65a0a09" width="606" alt="YouTube-Scroller topic discovery visualization" />
  </a>
</p>

<p align="center">
  <em>The Subtopics visualization uses multidimensional scaling to explore latent relationships between recurring title terms. The centre represents the most frequently occurring topics.</em>
</p>

<a id="search-results-and-filters"></a>
### Search results and filters

<p align="center">
  <a href="https://github.com/user-attachments/assets/f2fbcb99-822e-4e3e-8f34-edc094664cdc">
    <img src="https://github.com/user-attachments/assets/f2fbcb99-822e-4e3e-8f34-edc094664cdc" width="100%" alt="YouTube-Scroller search results for beat Skyrim" />
  </a>
</p>

<p align="center">
  <em>Search results for "beat Skyrim", with the mix slider adjusted to favour traditional videos over Shorts, demonstrating the granularity of the filtering options.</em>
</p>

---

<a id="requirements-and-tested-versions"></a>
## 🖥️ Requirements and tested versions

The application needs **Python** and an **internet connection**. It does not use Node.js at runtime, a frontend build step, a database or a YouTube API key.

### Versions used for the local smoke test

| Component | Version used for the local smoke test |
| --- | --- |
| Python | **3.13.5** |
| FastAPI | **0.128.2** |
| HTTPX | **0.28.1** |
| Uvicorn | **0.48.0** |
| JavaScript syntax check | Node.js **22.16.0** |

The checks above covered Python compilation, a local `GET /` request that returned the generated page, and JavaScript syntax parsing. They do **not** establish that every feature works against live YouTube results.

Python **3.15.3** is the latest stable release as of **19 December 2026**, but this project has not yet been tested on Python 3.15. Use the tested Python 3.13 environment for the closest match. See the [Python 3.15.3 release page](https://www.python.org/downloads/release/python-3153/).

<a id="browser-support"></a>
### Browser support

The page is designed for a recent desktop browser with support for CSS Grid, `IntersectionObserver`, Pointer Events, `localStorage`, CSS `color-mix()` and `aspect-ratio`. A complete browser/version compatibility matrix has not yet been tested.

<a id="youtube-client-identifiers"></a>
### YouTube client identifiers

The script currently sends these internal client identifiers when requesting YouTube data:

| Request context | Value in this version |
| --- | --- |
| WEB client version | `2.20261218.01.00` |
| ANDROID client version | `19.09.37` |
| Browser user-agent string | Chrome `131.0.0.0` on Windows 10 |
| Android user-agent string | YouTube Android `19.09.37`, Android 11 |

These are **not official compatibility guarantees or versions of a supported public API**. They are hard-coded values used by the current implementation and may stop working as YouTube changes its services.

---

<a id="installation"></a>
## 🚀 Installation

### 1. Install Python

The current development environment was tested with **Python 3.13.5**. Other Python versions have not been fully verified.

### 2. Download the project

Clone the repository or download its source code, then open a terminal in the project folder.

### 3. Create a virtual environment

This step is recommended to keep the project's dependencies separate from other Python applications.

**Windows (PowerShell):**

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
```

**macOS / Linux:**

```bash
python3.13 -m venv .venv
source .venv/bin/activate
```

### 4. Install the required libraries

Make sure your virtual environment is activated before installing the dependencies. The following commands will install the versions used for the local smoke test:

```bash
python -m pip install --upgrade pip
python -m pip install fastapi==0.128.2 httpx==0.28.1 uvicorn==0.48.0
```

These libraries will be installed inside `.venv`, rather than globally on your computer.

### 5. Start the application

Save the main application script in the project folder as `youtube_scroller.py` (or use its actual filename in the command below), then run:

```bash
python youtube_scroller.py
```

The script starts FastAPI at **http://127.0.0.1:8000** and attempts to open that address in your default browser.

Keep the terminal open while using the app. Press `Ctrl+C` in the terminal to stop it.

If port 8000 is already in use, change `PORT` near the top of the Python script. The default `HOST` is `127.0.0.1`, which keeps the server bound to the local computer.

**Note:** Whenever you want to run the application again, activate the virtual environment first, then execute the Python script.

---

<a id="configuration"></a>
## ⚙️ Configuration

The main settings are grouped near the top of `youtube_scroller.py`.

<a id="search-and-fetch-settings"></a>
### Search and fetch settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `TOPIC_TAGS` | `[]` | Extra search terms added to every query, e.g. `["minecraft", "speedrun"]` |
| `INITIAL_BATCH_SIZE` | `60` | Initial target number of matching videos |
| `BATCH_INCREMENT` | `40` | Increase in target batch size after each fetch |
| `MAX_BATCH_SIZE` | `300` | Maximum target batch size |
| `MAX_PAGES_PER_FETCH` | `40` | Maximum YouTube result pages scanned for one video fetch |
| `TIME_BUDGET_SECONDS` | `25` | Time budget for one video fetch |
| `LOOKUP_CONCURRENCY` | `12` | Maximum concurrent detail lookups |

<a id="topic-map-settings"></a>
### Topic-map settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `TOPIC_SCAN_PAGES` | `3` | Number of search pages used by the topic map |
| `TOPIC_SCAN_MAX_PAGES` | `6` | Maximum topic-map scan depth allowed by the endpoint |
| `TOPIC_TERM_LIMIT` | `24` | Maximum number of displayed terms |
| `TOPIC_MIN_OCCURRENCES` | `2` | Minimum title count for recurring terms |
| `TOPIC_SINGLETON_LIMIT` | `5` | Maximum number of one-off terms retained for the long tail |

<a id="server-settings"></a>
### Server settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Local server interface |
| `PORT` | `8000` | Local server port |

<a id="ai-content-filtering"></a>
### AI-content filtering

The **"Hide AI slop"** filter matches these words and expressions in **video titles and channel names only**. It uses a configurable regular expression (`AI_SLOP`) defined near the top of `youtube_scroller.py`.

The current expression targets several categories of AI-related terminology:

| Category | Targeted terms and expressions |
| --- | --- |
| AI-generated content | `AI-generated` |
| AI-labelled media | `AI voice`, `AI voiceover`, `AI story`, `AI stories`, `AI art`, `AI video`, `AI slop`, `AI music`, `AI cover`, `AI song` |
| Hashtags | Hashtags beginning with `#ai` |
| Generative AI tools | `Midjourney`, `ChatGPT`, `Stable Diffusion`, `ElevenLabs` |
| Speech generation | `Text-to-speech` |
| Video generation models | `Sora`, `Veo 3` |

Matching is case-insensitive.

The filter is a **keyword-based heuristic**, not an AI-content detector. It does not inspect thumbnails, descriptions, audio or video content. Consequently, it can produce false positives when legitimate content uses matching terminology, and it cannot identify AI-generated content that does not contain any of the configured terms.

To adjust the filter, edit the `AI_SLOP` regular expression in the Python script. You can add, remove or modify patterns according to the terminology you want to exclude.

---

<a id="how-the-topic-map-works"></a>
## 🧠 How the topic map works

The topic map is an exploratory summary of the sampled search-result titles, not a semantic understanding of the videos.

<a id="data-collection"></a>
### Data collection

1. The app scans the first few pages of search results.
2. It extracts words and adjacent two-word phrases from each title.
3. Each term is counted at most once per title. Common stopwords and words already present in the search query are excluded.
4. It builds co-occurrence patterns from terms that appear in the same titles.

<a id="positioning-and-interpretation"></a>
### Positioning and interpretation

5. Multidimensional scaling (MDS) turns similarities between those patterns into two-dimensional directions.
6. Frequency controls radial distance: common terms are pulled toward the centre; less frequent terms sit farther out.

The map can change between searches because YouTube's result ordering and the sampled titles can change. A term's coordinates are relative to the other terms in that particular sample. The axes do not have standalone meanings, and nearby terms should be read as a useful browsing hint rather than proof that two topics are semantically identical.

---

<a id="project-structure"></a>
## 🧩 Project structure

The current distribution is intentionally a single Python file. FastAPI serves the HTML, CSS and JavaScript embedded in that file.

```text
YouTube-Scroller/
├── youtube_scroller.py
├── README.md
└── .gitignore
```

There are no frontend packages to install. The browser code uses vanilla JavaScript and native browser APIs.

---

<a id="troubleshooting"></a>
## 🛠️ Troubleshooting

| Problem | Things to try |
| --- | --- |
| The browser does not open | Open `http://127.0.0.1:8000` manually. |
| Port `8000` is already in use | Change `PORT` in the script and restart. |
| YouTube returns an error or no results | Try again later, broaden the query, or check whether YouTube has changed its internal responses. |
| Filters return very few results | Loosen one or more filters; strict filters may reach the per-fetch page or time limit. |
| Topic map is empty | Try a broader query or increase `TOPIC_SCAN_PAGES` up to the configured maximum. |
| A filter has incomplete statistics | The corresponding metadata lookup may not be available for that video. |

---

## 📰 Postmortem

The README focuses on the practical aspects of the application: installation, configuration, features and usage. For a more detailed account of the project itself, its development process and the engineering decisions behind it, see the accompanying postmortem:

[**Code #9: Documenting a Custom YouTube Infinite Scroller (Python & FastAPI)**](https://medium.com/@emiliahoarfrost/code-9-documenting-a-custom-youtube-infinite-scroller-python-fastapi-2ce6e029c1b1)

The postmortem covers the backend architecture, topic-discovery visualization, adaptive masonry layout, technology choices and maintenance challenges of relying on YouTube's internal services.

---

<a id="license"></a>
## 📄 License

The project is released under the **MIT License**. Any derived projects such as a fork should include such a license and provide proper attribution with a link to this repository.
