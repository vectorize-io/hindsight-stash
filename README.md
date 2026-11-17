# stash-source-hindsight

Mount a [Hindsight](https://hindsight.vectorize.io) memory bank in
[Stash](https://github.com/strands-agents/stash), so a coding agent can `ls`, `cat`
and `grep` what Hindsight knows about a project, and its sessions go back to the bank.

The mount has two folders:

- `pages/`: the bank's knowledge pages, in their folders. Each page answers one
  question about the project, and Hindsight keeps it current.
- `memories/`: the bank's observation tree. Observations are grouped by topic, with an
  `index` file in each folder. Links between the files open in the mount.

`stash search` searches the pages. A search of `memories/` gives nothing, so grep it.

## Install

```sh
pipx install stash-source-hindsight
```

The package and its dependency `stash-plugin` are not on PyPI yet. Until then, install
both from their folders, as in [Develop](#develop).

Stash runs the program `stash-source-hindsight` from the daemon's `PATH`.

## Configure

```toml
[sources.project-memory]
kind = "plugin"
plugin = "hindsight"
description = "What Hindsight knows about this project"
settings = { bank = "coding-agent::my-repo" }
env = { HINDSIGHT_API_KEY = { from_env = "HINDSIGHT_API_KEY" } }
write_trajectory = true
```

| Setting | Required | Default | Description |
|---|---|---|---|
| `bank` | yes | | The id of the memory bank. |
| `url` | no | `https://api.hindsight.vectorize.io` | The Hindsight API, for a self-hosted server. It must be `https`, except on `localhost`. |
| `actor` | no | `stash` | Who writes the sessions. It goes in the `actor:` tag of each document. |

`HINDSIGHT_API_KEY` is the API key. Leave it out for a server with no authentication.

## Write-back

With `write_trajectory = true`, each agent session goes to the bank as a retain of its
transcript, in the shape that the Hindsight coding-agents plugin uses: the `conversation`
strategy, with the tags `source:chat`, `harness:stash` and `actor:<actor>`.

- On Hindsight 0.8.6 and later, a session is one document, `stash::<session>`, and
  each batch appends to it.
- On an older server, or a bank with `store_document_text = false`, each batch is its
  own document, `stash::<session>::<batch>`. Then a retried batch is never stored two
  times.

Each retain is async, so the agent does not wait for it.

### With the Hindsight coding-agents plugin

If the coding-agents plugin also runs in the same harness, each session goes to the bank
two times. Turn off its retain with `retainSessions: false`, and keep its recall if you
want it.

## How it reads the bank

One download of the page tree, the page export and the observation tree answers every
list, get and search for 60 seconds. Stash refreshes every cached file in one round,
so one round costs three calls. A file that the download does not have makes one
more download, at most once in 5 seconds.

## Limits

- Stash names each file `undated__<name>.md`, and a plugin cannot choose another name.
  The plugin rewrites the links of the observation tree to these names. Two files of
  one folder whose names give the same slug get different names from Stash, and a link
  to either one does not open.
- Stash lists the files only when the mount starts. A page or a topic that is new at the
  bank shows after `stash delete NAME --remove-data --yes` and `stash create`, or
  through a search.

## Develop

```sh
python3 -m venv .venv
.venv/bin/pip install -e <stash checkout>/integrations/plugin-sdk/python -e .
.venv/bin/python -m unittest discover -s tests
```
