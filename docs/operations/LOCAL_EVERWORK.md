# Run EverWork inside Mary

Use Mary’s existing website to find businesses near a job route, look up past federal janitorial contracts, and turn incoming cleaning quotes into tasks. One local Mary Core serves the website and owns the Command Center. The pinned EverWork service owns the quote builder and its SQLite database.

## First launch

Install Git, Python 3.12 and Node.js 24 or newer. Open a terminal in this MaryV2 checkout. Create a virtual environment once.

```sh
python -m venv .venv
```

On Windows PowerShell, install the dependencies and start Mary with the environment’s Python.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m scripts.run_everwork
```

On macOS or Linux, use the following commands. If your shell uses `python3`, use `python3 -m venv .venv` for the first step.

```sh
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m scripts.run_everwork
```

The first run fetches the pinned EverWork Git submodule if needed. Open the local Mary site on the same computer and choose **More → EverWork**. Keep the terminal open while working. Ctrl+C stops the three local processes. For subsequent runs use only the launcher command. [Open Mary locally](http://127.0.0.1:8080)

## Use the workspace

| View | What you can do |
| --- | --- |
| Prospects | Enter a city or US ZIP, choose a radius and industry, then collect up to 120 nearby OpenStreetMap listings per search. Repeating a search keeps existing records and their contact stages. Review the source, business site, phone or email when listed. |
| Awards | Look up up to six recent federal janitorial awards by California city or supported Southern California county. Open the USAspending record for the recipient, place of performance and amount. These are past awards. |
| Quotes | Open the local customer quote builder, submit an estimate, then refresh Quotes. Create a follow-up to put the estimate and quote reference in Mary’s Command Center. Repeating the action reuses the original task. |

In Mary’s web chat you can also type **Collect business listings in Lancaster, CA**. This collects all business types within five miles and reports actual save counts. Use the workspace to choose a different radius or category. Collection is on demand. New directory and award searches need internet access. Saved records, estimate calculations and follow-ups work locally without an AI subscription.

## Storage and connections

Mary uses her normal local data directory. The launcher prints the absolute EverWork database path. The default is `everwork/everwork.sqlite` under that directory. To reuse an existing EverWork database, set `EVERWORK_DB` to its full path before launch. Set `MARY_DATA_DIR` to choose a Mary data directory or to run a separate test instance. An existing hosted Mary’s private conversations and memories require a copy of her saved state. A Git checkout supplies the program and authored character material.

The launcher binds the website, Core and quote builder to this computer. Its default ports are 8080, 8787 and 3000. A configured hosted Core URL is overridden for this run. The Core and operator credentials stay server-side. A mobile token you have set for the website continues to apply. If a port is occupied, use three free ports, for example `python -m scripts.run_everwork --web-port 8081 --core-port 8788 --everwork-port 3001`. If you already run Mary Core against this data directory, stop it before starting the local launcher so only one Core writes Mary’s state.

To connect Mary Desktop or the terminal on the same computer, set a private `MARY_LOCAL_CORE_TOKEN` before starting this launcher. In the other app set `MARY_CORE_URL=http://127.0.0.1:8787` and `MARY_CORE_TOKEN` to that same value. Both surfaces then work with this running Core. The launcher generates a temporary credential when you omit the local token.

The quote builder link is local. A customer-facing public website or a phone connecting over the network needs a separate deployment configuration.
