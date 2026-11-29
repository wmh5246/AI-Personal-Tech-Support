# AI Personal Tech Support

AI Personal Tech Support is an individual IST 440W capstone for ordinary Windows PC users. It provides a local help desk interface with beginner-friendly AI replies and an optional scripted preview.

You can describe any Windows PC problem or choose one of five quick starts for Internet & Wi-Fi, Slow PC, Storage, Audio & Drivers, or Overheating & Gaming. Live replies can cite official support pages, guide you through one manual step at a time, and offer read-only Windows diagnostics with your permission.

## Windows prerequisites

- A 64-bit Windows 10 or 11 computer, PowerShell, and a web browser.
- 64-bit Python 3.12 with the Windows `py` launcher. The app was tested on Windows 11 with Python 3.12.14. [Python downloads for Windows](https://www.python.org/downloads/windows/)
- Git for Windows to clone the repository. [Git for Windows](https://git-scm.com/install/windows)
- Internet access for setup and live AI replies. The installed simulated preview runs without an API key or API charges.

## Install from PowerShell

Clone the repository or open PowerShell in an existing checkout.

```powershell
git clone https://github.com/wmh5246/AI-Personal-Tech-Support.git
Set-Location AI-Personal-Tech-Support
```

From the project root, check Python, create the virtual environment, and install the pinned packages.

```powershell
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

The version check should report Python 3.12.x, and the dependency check should report `No broken requirements found.` If PowerShell cannot find `py` or Python 3.12, install the Windows launcher and a 64-bit Python 3.12 runtime, then open a fresh PowerShell window. If the package installation fails because PyPI is unreachable, restore Internet access and rerun the install command.

The commands call the virtual environment's Python directly, so they work without running an activation script or changing PowerShell's execution policy.

## Configure live AI

1. Sign in to the OpenAI API platform, select your project, and create a secret API key. The key needs permission to use the Responses API and your chosen model. [OpenAI API key settings](https://platform.openai.com/api-keys)
2. Launch the app, expand **API configuration**, paste your key into the masked field, and choose **Configure API key**. The key stays in the current browser session. **Replace API key** and **Disconnect API key** cancel any pending diagnostic approval.
3. Send a troubleshooting message. The status above **API configuration** distinguishes a configured key from one that has authenticated a successful live request. If access fails, check the key, model access, or API credits. **Simulated preview** works without any of these.

### Use a local .env file instead

The app uses a key from `.env` when available at startup. A key entered in the sidebar overrides it for that browser session. After disconnecting or replacing a key, choose **Use .env key** to return to the file configuration.

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
notepad .env
```

Paste your key after `OPENAI_API_KEY=` in the local file. Git ignores `.env`. Keep the tracked `.env.example` key field blank. To select another model, set `OPENAI_MODEL` in `.env` to a model that supports the Responses API and Structured Outputs. The default is `gpt-5.4-mini`. A PowerShell setting such as `$env:OPENAI_MODEL = 'gpt-5.4-mini'` takes precedence for that terminal session. [GPT-5.4 mini model reference](https://developers.openai.com/api/docs/models/gpt-5.4-mini)

OpenAI API usage is billed separately from ChatGPT subscriptions. Live replies use input and output tokens, including recent live conversation history sent with each message. Check your API project billing and current model prices before using live mode. [API pricing](https://developers.openai.com/api/docs/pricing) · [OpenAI billing help](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)

## Launch

Run this from the project root, then open the local URL printed in PowerShell. The usual address is [127.0.0.1:8501](http://127.0.0.1:8501).

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Keep PowerShell open while using the app. Press **Ctrl+C** in that window to stop it. To choose a specific available port, append an option such as `--server.port 8502` to the launch command.

### Find your way around

Both views show the **AI Personal Tech Support** header. The homepage also shows the current reply mode, a problem input, and five **Quick starts**. Sending the first message opens the troubleshooting workspace with a compact header.

- The **left sidebar** holds **New troubleshooting session**, **Saved sessions**, the reply mode switch, **API configuration**, and **History & privacy**. Starting a new session clears the active chat, category, notes, sources, steps, and measurements.
- The **conversation** shows the session status, replies, numbered citations, guided steps, diagnostic requests and results, and the outcome. The chat input stays at the bottom as the session grows. Saved session titles appear in the sidebar.
- **Session details** shows the category and stage, diagnostic notes, troubleshooting activity, measurement summaries, retrieved references, and the report download. This panel sits to the right of the conversation on wide windows and below it on smaller ones.

### Choose a reply mode

- **Live AI.** The app starts in live mode when a key is configured. The app searches the bundled knowledge base locally. Sending a chat message or step feedback shares up to 11 recent live-mode messages, retained diagnostic notes and step outcomes, any manual category selection, matching reference summaries, and a bounded set of recent approved diagnostic results with OpenAI. See **What is shared with OpenAI?** in the workspace for the disclosure. Leave out passwords and other sensitive information. The first request can return structured guidance or propose a diagnostic. Each request is capped at 1,000 output tokens with no automatic retries.
- **Simulated preview.** Turn on **Simulated preview** in the sidebar to use local keyword matching and scripted replies. Preview is the default when the key is missing. It bypasses knowledge retrieval, local diagnostics, and OpenAI. Preview messages and notes stay local, including when you switch back to live mode.

### Follow a diagnostic session

A clearly described problem outside the five specialized categories uses **General Troubleshooting**, even when no knowledge base entry applies. When the description is vague or several symptoms compete for attention, the assistant asks which problem to tackle and can leave the category unselected. The automatic category can change on any reply as the user supplies evidence. Select a quick start on the homepage or open **Session details → Change category** in an active conversation to choose a category manually. The selection stays active until you change it or choose **Use automatic category**. **Session details** also shows the detected category when it differs from your selection.

The five stages are **Problem identification**, **Gathering diagnostic information**, **Evaluating possible causes**, **Guided troubleshooting**, and **Resolution or escalation**. The stage reflects what the assistant is doing in its current reply, so it may skip ahead to a safe observation or return to diagnostic questions when new details come in.

Open **Diagnostic notes** in **Session details** to review the original description, reported details, possible causes, and open questions. Live notes retain user-reported details after those messages leave the recent-chat window. The app checks excerpts against the user's own words and filters questions out of symptom and result notes. During information gathering, the chat surfaces a follow-up question when the model leaves it only in the notes. Possible causes remain hypotheses, and unknown details are left blank. A malformed reply leaves the last valid notes and stage in place. Expand **Troubleshooting activity** for step outcomes and **Measurements** for summaries of completed checks when available.

**Built-in safety guidance** appears in live and preview sessions for recognized English reports of an immediate electrical hazard, such as a burning smell from the laptop, smoke from the computer, or a sparking charger. The app tells the user to stop using the equipment, turn it off and disconnect external power if safe, and have a qualified professional inspect it before using or charging it again. The app gives this guidance locally, before contacting OpenAI or offering any diagnostic. The safety notice stays in place for the rest of the conversation. After qualified inspection, start a new session for ordinary troubleshooting. The safeguard recognizes specific English expressions and can miss unfamiliar wording or misinterpret complex negation. [Manufacturer guidance on conditions requiring immediate action](https://download.lenovo.com/pccbbs/pubs/m70s_m80s/html_en/en/Conditions_that_require_immediate_action.html)

### Try and report a troubleshooting step

A guided step shows a title, manual instructions, what to look for, and any safety warnings or prerequisites. Try the step only if it fits your situation. Use **Problem solved**, **Still having the problem**, or **Unable to complete this step** to report the outcome. You can type an optional description with any outcome. The app records your choice before requesting a follow-up, even if the request fails. An incomplete step stays unverified, and a confirmed result of **Problem solved** ends active guidance for that turn. Only the current step has feedback controls, while earlier steps and reported outcomes remain visible in the conversation.

Troubleshooting actions are manual. When appropriate, the assistant starts with an observation or a reversible action and explains risks before more disruptive steps. The conversation can be reset locally at any time.

### Keep a local session history

Expand **History & privacy** in the sidebar and enable **Save session history locally** to save conversations and approved diagnostic results in SQLite. Saving starts off in each browser session. The Windows database lives at `%LOCALAPPDATA%\AI Personal Tech Support\sessions.sqlite3`, outside the project. Live and simulated preview conversations are labeled and stored separately.

The database is unencrypted and can contain personal information from the conversation. Turning saving off stops automatic saves and keeps previously saved records. To clear all records, select **Confirm deleting all saved sessions** in **History & privacy**, then choose **Clear saved history**.

If two tabs resume the same saved conversation, the first edit saved to the database takes precedence. A tab working from an older version warns you and keeps its own unsaved conversation on screen. Copy any details you want to keep before choosing **Resume saved session** to open the newer record. The application does not automatically merge the two chats.

Choose a conversation in **Saved sessions** and select **Resume saved session** to restore chat, notes, citations, steps, outcomes, and diagnostic cards. Earlier readings retain their UTC timestamps and appear as **Historical diagnostic**, separate from readings collected in the current session. Resuming makes no OpenAI request and restores no pending diagnostic approvals. A saved live session needs a configured key to send new messages.

The selector shortens long titles at word boundaries and marks the selected session **Open in this workspace** when it is already active. Open **Manage selected session** to see the longer title and update date, rename the session, or delete the record. Select **Confirm deleting this session** to enable **Delete selected session**. Deleting an open record leaves the current conversation in memory. Start a new troubleshooting session to save a new record.

If saved history becomes unreadable, you can continue troubleshooting with saving turned off. To start with an empty history, stop the app, move the history database and any matching SQLite sidecar files to a private backup folder, and start the app again. Enabling saving creates a new database on the next eligible session. The backup can still contain private data.

### Confirm an outcome or download a report

The session distinguishes troubleshooting in progress, a user-confirmed resolution, an unresolved problem, and a recommendation for professional assistance. Use **Problem solved** on a guided step or **Mark problem resolved** in the conversation to confirm success. Use **Mark problem unresolved** or **Reopen troubleshooting** to update the outcome. A **Professional assistance recommended** warning in the conversation explains the reason and highlights advice already given. The user decides whether to contact anyone.

Choose **Download diagnostic report** in **Session details** to save a plain-text summary. The escalation warning also offers **Download report for technician**. Both controls generate the same local report, with sections for user reports, validated measurements, possible causes, troubleshooting outcomes, and cited source URLs. Escalation advice already provided in the session can appear in the report. The app applies credential redaction to saved content and reports. Review the report for personal details before sharing it. Report generation is available in simulated preview and requires no additional OpenAI request.

Redaction covers configured keys and recognizable patterns, including common quoted credential fields and punctuation in password values. Personal details and unfamiliar credential formats may remain. Previously saved records, backups and downloaded reports can still contain their original contents.

### Available diagnostics

| Diagnostic | What it measures | How it collects the data |
| --- | --- | --- |
| System drive disk space | Windows system drive letter, total, used and available capacity, and percentage used. | Asks Windows for the system directory, then uses Python's `shutil.disk_usage` on that drive root. |
| System information | Windows version and build, native architecture, CPU model and logical processor count, installed RAM, and GPU models when available. | Uses Windows system information and a fixed local query for graphics model names. |
| System resource usage | Overall CPU usage over a short interval, duration of the sample, and total, used and available physical memory. | Samples Windows CPU timing counters and reads Windows physical memory information. Used memory is total minus available. |
| Network status | Whether an active adapter was detected, adapter types, operational status, and link speeds when exposed by Windows. | Runs a fixed local Windows adapter query for the required fields. Internet connectivity is reported as untested. |

The diagnostics use the standard library and Windows interfaces, so the existing setup commands install all required Python packages. Graphics and adapter data use bounded, fixed local CIM queries through the Windows PowerShell included with Windows. The checks run under a standard user account. Windows may report only some of the fields. Cards show capacities in GiB, percentages, sampling duration in seconds, and link speeds in Mbps. The API receives exact byte counts and each result's UTC timestamp and status. [Microsoft GetSystemTimes reference](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getsystemtimes) · [Microsoft CIM query reference](https://learn.microsoft.com/en-us/powershell/module/cimcmdlets/get-ciminstance)

[diagnostic_registry.py](diagnostic_registry.py) defines the four tool schemas, consent disclosures, execution handlers, result validation, and display fields. On each live turn, the model compares the observation that would help next with these tool definitions. It can ask a clarifying question, use a relevant recent result, or propose one tool. A structured reply that explicitly selects a registered tool can trigger one additional API request to obtain its native function call. The registry accepts zero arguments for each tool. [OpenAI function calling guide](https://developers.openai.com/api/docs/guides/function-calling)

- **Allow diagnostic** authorizes the specific read-only check shown in the card and shares the listed result with OpenAI for interpretation. The local checks make no network requests. The adapter check omits names, identifiers, addresses, and Wi-Fi credentials. The hardware and resource tools collect no computer names, serial numbers, or process lists.
- **Decline** skips collection and lets troubleshooting continue manually. The assistant can use a different relevant diagnostic on a later turn, and each new check requires its own consent. **Simulated preview** or **New troubleshooting session** cancels a pending request.

The app displays the outcome before sending one interpretation request paired with the original tool-call ID. Every request uses `store=False`. The interpretation request disables tool calls. A failed interpretation leaves the card in the chat. The active session retains approved measurements separately from reported facts and can share relevant recent results across tools on later live turns. A new session clears the cards and measurements. [OpenAI guide to stateless reasoning](https://developers.openai.com/api/docs/guides/reasoning#preserve-reasoning-without-stored-responses)

## Local knowledge base

[data/knowledge_base.json](data/knowledge_base.json) contains 25 original troubleshooting summaries, five for each specialized category. Each entry has a stable ID, title, category, symptoms, possible causes, basic diagnostic steps, safety considerations, and the publisher, title, and URL of its source. The entries draw from 15 official pages by Microsoft Support, Dell Technologies, Intel, and AMD. The entry titles identify the focused summaries, and the source titles identify the publisher's articles.

[knowledge_base.py](knowledge_base.py) validates the file and builds an in-memory index on the first live search. It represents titles and symptoms as sparse TF-IDF vectors and ranks them by cosine similarity. The latest evidence drives retrieval. The original problem and retained symptoms help with short follow-ups, and findings that argue against an earlier explanation can suppress weak matches. Generic overlaps such as “update” and “install” alone are insufficient. A manual selection can give a relevant entry a small ranking preference. Previous automatic categories do not affect ranking. The retriever returns up to three entries and can return none for weak or competing matches.

Reference summaries are passed as data, separate from the assistant's instructions. The model can return IDs for entries it used. The app accepts only IDs from that turn's retrieval results and uses the bundled title, publisher, and URL to render numbered links beneath the reply. It keeps links with their original reply. **Retrieved references** in **Session details** lists entries supplied for the latest request. **Sources cited for this reply** lists entries the model cited and the app could validate. When no source is cited, the reply is labeled **General AI guidance**. ID validation verifies which material was available for the turn. It cannot independently verify that the source supports every recommendation.

On another Windows computer, follow the existing clone and dependency installation instructions above. The corpus ships with the project, and the index builds automatically. To validate and build it without an API key, run the following from the project root.

```powershell
.\.venv\Scripts\python.exe -m knowledge_base
```

The command should report `Indexed 25 troubleshooting entries.` Restart Streamlit after changing the bundled data. The local index requires no database service, model download, or paid embedding calls. If the data file is missing or invalid, **Retrieved references** reports that the knowledge base is unavailable and live chat can continue with general guidance.

## Verify the app

Run the automated tests from the project root. Tests use mocked OpenAI responses and need no key.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Try these scenarios in the browser.

| Action | Expected outcome |
| --- | --- |
| Open the app. | The homepage shows the reply mode, a problem input, and five **Quick starts**. The sidebar offers session navigation and settings. |
| Turn on **Simulated preview**, select **Internet & Wi-Fi**, and send `My Wi-Fi disconnects during video calls.` | The workspace keeps the **AI Personal Tech Support** heading and shows the category and status in **Session details**. Your message and a **Simulated response · Placeholder** appear without using the API. |
| In live mode, send `My PC is acting up.` | A loading indicator appears while the app waits for OpenAI. The live reply asks what is happening, the category remains unselected, and the stage is **Problem identification**. |
| Follow up with `My Windows 11 laptop drops Wi-Fi during calls. My phone stays connected.` | **Session details** shows **Internet & Wi-Fi**. **Retrieved references** can show matching entries, and **Diagnostic notes** can show Windows 11 and the reported symptoms. |
| Open **Change category** in **Session details** and choose **Storage**. Open it again and choose **Use automatic category**. | **Session details** shows the manual selection, then returns to the detected category. The conversation stays visible and the controls make no API requests. |
| In a fresh live session, send `Windows Update fails with error 0x80070002 and will not install.` Follow with `I have 250 GB of free storage available and have restarted several times.` | The assistant should classify the issue as **General Troubleshooting** once the issue is clear. No low-storage references should be shown. The assistant should use the free-space and restart reports to choose a different line of inquiry. |
| In a fresh live session, send `My Bluetooth headphones say connected but I hear no sound. Give me one safe check and use a supplied reference if it supports the check.` | Look for one step and a numbered link displaying the original article title and publisher when the assistant cites the retrieved source. Any source link should stay with that reply after the next turn. |
| Try each of the three step feedback buttons in separate live sessions. Add a short observation with one of them. | The outcome and optional note appear in **Troubleshooting activity**. **Problem solved** moves to **Resolution or escalation** and shows a confirmation in the conversation. The other outcomes can produce a new step, question, or escalation. Each outcome starts a follow-up and retires that step's controls. |
| In a fresh live session, send `Can you check the available space on my Windows system drive?` Wait for the permission card, then choose **Allow diagnostic**. | The card appears before any collection. After approval, the chat shows measured drive statistics, a usage bar, and a separate AI interpretation. Compare the reading with Windows Storage settings for the same drive. |
| Repeat the disk-space request in a fresh session and choose **Decline**. | The card shows the declined status without measurements, and the assistant can continue with a question or a manual check. |
| Open a new permission request, then switch to **Simulated preview** or click **New troubleshooting session**. | Preview cancels the pending request. A new session also clears earlier measurements. Neither action runs a diagnostic. |
| Try sending a message made of only spaces. | The conversation stays unchanged. If the browser submits the message, the app asks for a description. |
| Click **New troubleshooting session**. | The homepage returns. The active chat, category, notes, sources, measurements, and steps clear. |
| In simulated preview, send a message and enable local saving in **History & privacy**. Stop Streamlit with **Ctrl+C**, run the launch command again, and open the app in a new browser session. Choose **Resume saved session**. | The saved preview conversation opens with no OpenAI request. Saving starts off in the new browser session. Expand **Manage selected session** to rename it or confirm deletion. |
| In a saved live session with a measured result, choose **Resume saved session**. | The conversation card retains its collection time and shows **Historical diagnostic**. **Measurements** in **Session details** also marks it as historical. A new diagnostic requires a new consent request. |
| After a troubleshooting step, mark the problem resolved or unresolved, then choose **Download diagnostic report** in **Session details**. | The text file shows the chosen status, recorded outcomes, measurement timestamps, and cited documentation. The download requires no extra AI call. |
| In a session that recommends professional assistance, choose **Download report for technician** in the warning card. | The conversation shows the reason for escalation and any relevant advice already recorded there. The text file includes the escalation guidance. |
| Open an active conversation at approximately 1920 × 1080 and 1366 × 768, then narrow the window further. | The conversation has more space than **Session details** in the side-by-side layout. The panel moves below the conversation at narrower widths, and the chat input remains accessible. |

Try each of these in a fresh live session and look for the expected title under **Session details → Retrieved references**.

| Category | Test message | Expected top title |
| --- | --- | --- |
| Internet & Wi-Fi | My Wi-Fi disconnects during video calls. | Wi-Fi drops during calls or streaming |
| Slow PC | The PC is slow at startup. | Windows takes a long time to start |
| Storage | My C: drive is almost full and Windows shows a low disk space warning. | Low free space on the system drive |
| Audio & Drivers | My Bluetooth headphones say connected but I hear no sound. | Bluetooth headset connects without sound |
| Overheating & Gaming | My laptop overheats and shuts down unexpectedly while gaming. | Laptop gets hot and shuts down during use |

For a no-match check, send `My PC is acting up.` in a fresh live session. **Retrieved references** should say **No relevant entries found**, and the assistant can ask for more detail.

To review proactive selection, start a fresh live session for each prompt below. Decline or cancel any proposal when testing selection alone. These are expected model behaviors.

| Prompt | Expected response |
| --- | --- |
| My computer has been running slowly lately, and I think my C: drive might be almost full. | Offer the disk diagnostic. |
| Windows keeps telling me that I am running out of storage. | Offer the disk diagnostic. |
| I cannot install a game because there might not be enough disk space. | Offer the disk diagnostic and account for the possibility of a different installation drive. |
| My Bluetooth headphones are connected, but I cannot hear any sound. | Continue with audio troubleshooting. |
| My PC is acting up. | Ask for more detail. |

For a two-turn check, send `My computer has been running slowly lately.` and wait for a clarifying question. Reply `Slow all the time.` Once the assistant has enough context to check system-drive capacity, expect the diagnostic permission card. Choose **Decline** to verify that the conversation can continue with manual guidance.

To review each tool, try these prompts in separate live sessions. Check the permission card before approving or declining.

| Test prompt | Expected diagnostic |
| --- | --- |
| Windows tells me the system drive is almost full. | System drive disk space. Compare the result with **Settings → System → Storage**. |
| I need the CPU, graphics model and installed RAM on this PC to check a game's requirements. | System information. Compare with **Settings → System → About** and the display adapter section of Device Manager. |
| The whole PC is slow right now. Can you see whether the CPU or RAM is under load? | System resource usage. Compare with Task Manager during the slowdown. Values can change between samples. |
| Web pages will not load on this PC. Is its Wi-Fi or Ethernet adapter active? | Network status. Compare with **Settings → Network & internet**. An active adapter alone cannot confirm internet access. |

To verify all four local collectors independently of the browser and OpenAI, run this from the project root. It performs the read-only checks and prints only their status.

```powershell
.\.venv\Scripts\python.exe -c "from diagnostic_registry import DIAGNOSTIC_TOOLS; print({name: tool.run().status for name, tool in DIAGNOSTIC_TOOLS.items()})"
```

### Milestone 6 live AI validation

The project owner tested the live OpenAI integration using simulated user-reported troubleshooting scenarios. The review verified General Troubleshooting classification, improved retrieval relevance for Windows Update error `0x80070002`, appropriate clarification for ambiguous descriptions, and retention of reported diagnostic details. It also verified relevant source citations alongside AI replies, structured troubleshooting steps, all three step feedback options, and visible session reset behavior.

These results describe how the application responded to simulated reports and outcomes. They provide no evidence of an actual hardware repair.

### Milestone 8 manual validation

The project owner verified that the model proactively offered system resource, system specification, and network diagnostics. The app collected and displayed actual local measurements, requested separate consent for each check in a sequence, and let the model reason from multiple results in the same session. Declining a request let troubleshooting continue without collecting data. The review also verified that a session reset cleared the visible diagnostic results.

### Milestone 10 validation

The final application met the project's 80% objective for safe, relevant troubleshooting guidance. Each evaluation used the same ten predefined scenarios.

| Evaluation | Scenarios passed | Finding |
| --- | ---: | --- |
| Initial implementation tested in Milestone 10 | 6/10 (60%) | Established the baseline for the subsequent corrections. |
| Before the final safety corrections | 8/10 (80%) | The Windows Update reply lacked an actionable follow-up in chat. The burning-smell reply did not require professional inspection before reuse. |
| Final corrected build | **9/10 (90%)** | Both cases passed. Ethernet diagnostic selection (L04) was the remaining miss. |

The final evaluation scored the first response from a fresh session in each case. Nine cases used `gpt-5.4-mini`. In the burning-smell case (L08), the application itself immediately directed the user to stop and seek inspection. The scenarios used synthetic problem descriptions and supplied measurements where needed. Diagnostic proposals stopped at the consent prompt. The score measures the guidance a user received on this set of cases.

**All 141 automated tests passed on the development Windows PC.** The suite includes nine regression tests added during the final safety corrections. To reproduce the automated checks, run the unittest command in **Verify the app**, followed by `.\.venv\Scripts\python.exe -m pip check`. Separate checks exercised the Streamlit interface in Chrome and Edge using scripted responses and compared all four real diagnostic collectors with Windows information on the development PC.

The development checkout retains the three evaluations, first responses and screenshots under the Git-ignored `downloads/milestone10-evidence/` directory. **Clean installation and reproduction of the demonstrated functionality on a separate Windows computer remain pending.**

## Current limitations

Live replies, categories, stage, citation choices, and steps depend on the model and the details you provide. TF-IDF depends on word overlap. It can miss unfamiliar wording or multiple issues in one report, and its handling of findings that contradict an earlier cause uses a few text patterns. A reported capacity can lower the relevance of storage references, but the app cannot confirm which drive it describes or whether Windows has enough space. The corpus covers the five specialized topics, so General Troubleshooting often has no matching references. The simulated preview demonstrates category and initial-stage behavior with keyword rules and scripted questions. It bypasses live step creation and retrieval. Messages are limited to 2,000 characters. Chat, notes, sources, and outcomes are kept in the active Streamlit session.

Model-driven tool selection can vary between identical inputs. In the final Ethernet scenario (L04), the assistant asked the user to read the adapter status manually even though the network diagnostic could collect it with consent. This is an accepted limitation of the release. A relevant clarifying question is useful when the answer could change which diagnostic to use. The timestamped diagnostic card is the authoritative reading if the AI paraphrases a value or its units incorrectly. Live mode requires a model that supports both function calling and Structured Outputs.

### Measurement limits and units

- **Disk and resources.** Disk capacity covers the Windows system drive of the machine running Streamlit. The CPU check uses a nominal 0.25-second sample and displays the actual sampling duration. Memory usage reflects the moment of collection. A normal snapshot cannot rule out an intermittent performance problem. Overall CPU usage is unavailable when Windows reports multiple processor groups.
- **Hardware and network.** Windows may omit hardware properties or adapter speeds. PowerShell or CIM restrictions can produce partial results. The network diagnostic shows up to 32 visible adapters. When the list is truncated, the app labels it partial and leaves active status unknown unless an active adapter was observed. It reports internet reachability as untested.
- **Units.** Diagnostic cards label disk and memory capacities in GiB, utilization in percent, CPU sampling duration in seconds, and link speed in Mbps. The app sends capacity values to OpenAI in bytes. Use matching units and sampling intervals when comparing the card with Windows tools.

### Windows Update classification and retrieval

During Milestone 5 manual testing, reporting Windows Update error `0x80070002` led to a **Storage** classification and a storage-related reference. After the user reported **250 GB of free storage**, the assistant recognized that insufficient storage was unlikely. The category stayed **Storage**, and retrieval continued to return storage-related references.

The earlier implementation fed the previous automatic category into both the model's retained notes and the retriever's category preference. That preference could favor marginal storage matches from overlapping words such as “update,” “install,” or “free storage.” Milestone 6 keeps the previous category as a model hint and removes it from retrieval ranking. The original error and the recent free-space finding are covered by a regression test that uses local retrieval and mocked model replies.
