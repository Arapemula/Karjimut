<div align="center">
  <img src="https://raw.githubusercontent.com/Arapemula/Karjimut/main/sleep-mcp/assets/karjimut_banner.png" alt="Karjimut Mascot Banner" width="620" />

  <h1>Karjimut</h1>

  <p>
    <strong>Stop Paying the AI Amnesia Tax.</strong><br />
    <em>Give your AI coding assistant a real long-term memory — cut token bills by up to 86%, stop repeating yesterday's bugs, and prevent accidental code breakage.</em>
  </p>

  <p>
    <a href="https://pypi.org/project/karjimut/"><img src="https://img.shields.io/pypi/v/karjimut?style=for-the-badge&color=2563EB&label=PyPI" alt="PyPI Version" /></a>
    <a href="https://pypi.org/project/karjimut/"><img src="https://img.shields.io/pypi/dm/karjimut?style=for-the-badge&color=0EA5E9&label=Downloads" alt="PyPI Downloads" /></a>
    <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10+" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge" alt="MIT License" /></a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Cursor-Supported-111827?style=flat-square" alt="Cursor" />
    <img src="https://img.shields.io/badge/Claude_Code_%26_Desktop-Supported-111827?style=flat-square" alt="Claude Code & Desktop" />
    <img src="https://img.shields.io/badge/Windsurf-Supported-111827?style=flat-square" alt="Windsurf" />
    <img src="https://img.shields.io/badge/Antigravity_IDE-Supported-111827?style=flat-square" alt="Antigravity IDE" />
    <img src="https://img.shields.io/badge/VS_Code_Cline_%2F_Roo-Supported-111827?style=flat-square" alt="VS Code Cline and Roo" />
    <img src="https://img.shields.io/badge/100%25_Local_%26_Private-Zero_Telemetry-10B981?style=flat-square" alt="100% Local and Private" />
  </p>

  <p>
    <a href="#quick-start">⚡ Quick Start</a> &nbsp;·&nbsp;
    <a href="#before-and-after">💬 Before &amp; After</a> &nbsp;·&nbsp;
    <a href="#how-it-helps-you-every-day">✨ Features</a> &nbsp;·&nbsp;
    <a href="#proven-results">📊 Verified Results</a> &nbsp;·&nbsp;
    <a href="#desktop-control-center">🖥️ Desktop App</a> &nbsp;·&nbsp;
    <a href="#frequently-asked-questions">❓ FAQ</a>
  </p>
</div>

---

> [!TIP]
> **New in v2.1.0:** Now ships with **Context Shield** (smart code maps before edits + clutter-free error highlights) and **Self-Healing Memory** (automatically checks old notes against your live code so your AI never follows outdated advice).

---

## Before and After

Think about what happened the last time you opened a fresh AI chat on an ongoing project:

<table width="100%">
  <tr>
    <th width="50%">😫 Monday Morning — Without Karjimut</th>
    <th width="50%">🚀 Monday Morning — With Karjimut</th>
  </tr>
  <tr>
    <td valign="top">
      <ol>
        <li>You open a new chat: <em>"Add the new invoice endpoint."</em></li>
        <li>Your AI <strong>forgets your project rules</strong> and picks the wrong conventions.</li>
        <li>It reads <strong>entire huge files</strong> and burns quota just looking around.</li>
        <li>Tests fail — it swallows <strong>400 lines of noisy logs</strong> and repeats an approach that already failed on Friday.</li>
        <li>You spend 20 minutes correcting it, hit your usage cap early, and everything is forgotten again tomorrow.</li>
      </ol>
    </td>
    <td valign="top">
      <ol>
        <li>You open a new chat: <em>"Add the new invoice endpoint."</em></li>
        <li>Your AI wakes up <strong>already briefed</strong> on your stack, folders, and rules.</li>
        <li>Before editing, it checks a <strong>smart map (~79% fewer tokens)</strong> that flags every connected file so nothing breaks.</li>
        <li>If an error hits, it pulls the <strong>exact proven fix + failed-try warnings</strong> from trimmed logs (~93% slimmer).</li>
        <li>When you step away for coffee, Karjimut quietly distills the session and verifies every saved note against live code.</li>
      </ol>
    </td>
  </tr>
</table>

<p align="center">
  <strong>No manual <code>/remember</code> commands. No prompt babysitting. Install once and code normally.</strong>
</p>

---

## Quick Start

Ready in under 60 seconds with three steps:

### 1. Install
```bash
pip install karjimut
```
> *Prefer not to install globally? Run `uvx karjimut setup` directly.*

### 2. Connect Your AI Editors Automatically
```bash
karjimut setup
```
Karjimut detects your installed AI tools — **Cursor**, **Claude Desktop / Claude Code**, **Windsurf**, **Antigravity IDE**, and **VS Code (Cline / Roo Code)** — and configures them safely in one shot. No manual config editing needed.

### 3. Open Your Project and Code Normally
Start a chat like you always do. Behind the scenes, your AI automatically loads your project briefing at session start, guards edits, recalls past fixes on errors, and saves new lessons when you finish.

---

## How It Helps You Every Day

```mermaid
flowchart LR
    A["1. Open Fresh Chat — AI Wakes Up Briefed"] --> B["2. Before Editing — Smart Map Spots Every Caller"]
    B --> C["3. Hit an Error? — Proven Fix & Dead-End Guard"]
    C --> D["4. Take a 5-Min Break — Auto-Cleanup & Self-Healing"]
    D --> E["5. Git Push & Pull — Whole Team Inherits Fixes"]
    E -. Next Session .-> A
```

<table width="100%">
  <tr>
    <td width="50%" valign="top">
      <h3>🧠 1. Instant Project Briefing</h3>
      <p>Every new chat starts with a crisp, always-current snapshot of what your project does, your tech stack, key folders, and strict rules — <strong>without replaying thousands of old chat tokens.</strong></p>
      <ul>
        <li>Stops AI from drifting away from your coding standards</li>
        <li>Works even across fresh chats or after context resets</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>🛡️ 2. Context Shield (Save Tokens Without Dumbing Down AI)</h3>
      <p>Cheap token cutters chop away important details and make your AI retry twice as much. <strong>Context Shield cuts around what matters instead:</strong></p>
      <ul>
        <li><strong>Smart Code Map:</strong> Shows file structure and <strong>100% of dependent files</strong> before edits (~79% fewer tokens)</li>
        <li><strong>Clutter-Free Error Logs:</strong> Trims ~93% of passing test noise while keeping <strong>100% of the real failure</strong> intact</li>
        <li><strong>Dead-End Guard:</strong> Warns your AI away from fixes that already failed on your current branch</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🌙 3. Coffee-Break Consolidation &amp; Self-Healing</h3>
      <p>Step away for 5 minutes and Karjimut tidies everything automatically in the background:</p>
      <ul>
        <li>Turns messy work notes into crisp project rules &amp; reusable fixes</li>
        <li>Cleanly retires outdated rules when your architecture evolves</li>
        <li><strong>Self-Healing Check:</strong> Cross-checks saved notes against live code so deleted or renamed files never mislead your AI</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>🤝 4. Team Memory via Normal Git</h3>
      <p>Stop solving the same environment or setup bug five times across five laptops:</p>
      <ul>
        <li>Exports clean, merge-friendly team memory inside your repository</li>
        <li>When teammates run <code>git pull</code>, their AI instantly inherits every verified fix and project rule</li>
        <li>Built-in signature verification prevents tampered rules from sneaking into teammates' sessions</li>
      </ul>
    </td>
  </tr>
</table>

---

## Proven Results

Everything below is measured directly on real multi-session coding workflows — optimizing for **both** lower token bills and **full AI accuracy** (zero dumbing-down):

| Metric | Real Measured Result | What It Means in Practice |
| :--- | :---: | :--- |
| **Active Context Overhead** | **Up to 86.8% Less** | Long sessions stay sharp without constantly hitting context limits |
| **Net Savings (All Overhead Included)** | **57.2% Net Saved** *(Break-Even at Session 2)* | Pays back setup &amp; background overhead by your second session |
| **Code Navigation Tokens** | **78.7% Less** *(100% impact coverage)* | Your AI stops reading full files blindly yet still sees every affected caller |
| **Terminal &amp; Test Log Tokens** | **93.3% Less** *(100% root cause kept)* | Passing noise vanishes while the real error block arrives intact immediately |
| **Bug Fix Lookup Speed &amp; Accuracy** | **Up to 17.7x Faster · 100% Top-1 Match** | Instant recall of solved issues with **0% wrong cross-project matches** |
| **Architecture Rule Retention** | **100% Active Kept · 100% Old Retired** | Strict rules stay enforced; replaced rules are cleanly forgotten |

---

## Desktop Control Center

Prefer a visual dashboard to inspect what your AI remembers, tweak rules in plain English, or watch your token savings climb? Launch the built-in desktop app anytime:

```bash
karjimut
```

<table width="100%">
  <tr>
    <td width="160" align="center" valign="middle">
      <img src="https://raw.githubusercontent.com/Arapemula/Karjimut/main/sleep-mcp/assets/karjimut_logo.png" alt="Karjimut Desktop App" width="115" />
    </td>
    <td valign="top">
      <ul>
        <li><strong>📊 Live Token Savings Dashboard:</strong> See exactly how many tokens and retries you have saved across every project.</li>
        <li><strong>🪪 Plain-English Core Editor:</strong> Review, refine, or 1-click undo your project briefing anytime.</li>
        <li><strong>🧰 Searchable Fix Library:</strong> Browse, verify, or clean up bug fixes your AI has collected.</li>
        <li><strong>🔑 Use Any AI Key — Or None at All:</strong> Plug in Gemini, OpenAI, Claude, Groq, OpenRouter, local Ollama, or run <strong>100% free &amp; offline with no API key required</strong>.</li>
      </ul>
    </td>
  </tr>
</table>

---

## 100% Local, Private, and Safe by Default

- **Zero Telemetry:** No accounts, no tracking, no analytics, no data uploaded to external servers.
- **Lives on Your Machine:** Your project memory stays locally inside your workspace and user directory.
- **Automatic Secret Redaction:** API keys, auth tokens, and credentials are scrubbed automatically before anything is saved.
- **Open Source (MIT):** Free forever for solo builders, startups, and engineering teams.

---

## Frequently Asked Questions

<details>
<summary><strong>1. Do I need to pay for another LLM API key to use Karjimut?</strong></summary>
<br />
<strong>No.</strong> Karjimut works <strong>100% free offline</strong> with zero API keys. If you want AI-written summaries during idle cleanup, you can optionally plug in an existing Gemini, OpenAI, Claude, Groq, OpenRouter, or free local Ollama key in the desktop app.
</details>

<details>
<summary><strong>2. Will token compression hurt my AI's coding quality?</strong></summary>
<br />
<strong>No — preventing that trap is Karjimut's #1 design goal.</strong> Short command outputs pass through untouched automatically, long error logs preserve full failure blocks and surrounding code lines, and pre-edit code maps show <strong>100% of dependent files</strong> so refactors stay safe. If the AI ever wants the complete raw terminal output, it stays saved locally on disk.
</details>

<details>
<summary><strong>3. Do I have to remember special prompts or commands while coding?</strong></summary>
<br />
<strong>No.</strong> Running <code>karjimut setup</code> installs automatic editor rules so your AI loads project memory, saves progress, checks past fixes, and runs background cleanup without you typing anything special.
</details>

<details>
<summary><strong>4. Optional Power CLI Commands (For Terminal Fans)</strong></summary>
<br />

```bash
karjimut                             # Open Desktop Control Center
karjimut setup                       # Auto-connect all supported AI editors
karjimut shield index                # Build/refresh your workspace code map
karjimut shield preflight <file>     # Preview smart map & affected callers for a file
karjimut shield exec -- <command>    # Run tests/builds with clutter-free output + raw archive
karjimut shield stats                # View Context Shield token savings
karjimut team-key                    # Generate a shared secret for signed team Git sync
```

</details>

---

<div align="center">
  <h3>Give Your AI a Real Memory Today</h3>
  <p>
    <code>pip install karjimut &amp;&amp; karjimut setup</code>
  </p>
  <p>
    If Karjimut saves your tokens and debugging hours, consider leaving a ⭐ on <a href="https://github.com/Arapemula/Karjimut">GitHub</a>!
  </p>
  <p>
    <sub>MIT License · Built by <strong>Naufal Arhab Fadhil Muhammad</strong> · © 2026 Karjimut</sub>
  </p>
</div>
