# emd-finder

Internal web app that surfaces exact match domain (EMD) and partial match domain
(PMD) opportunities: seed keywords → keyword discovery → collapse each keyword
into a one-word domain candidate → check availability → attach monthly search
volume → register link.

## Running

```sh
pip install -r requirements.txt
uvicorn app:app --port 6060 --reload    # → http://localhost:6060
```

Requires the [keyword-research](https://github.com/luffyofproduct/keyword-research)
app running on port 7070 — keyword discovery is delegated to it.

Copy `.env.example` to `.env` and fill in your Keywords Everywhere API key.

Full documentation is in [CLAUDE.md](CLAUDE.md).
