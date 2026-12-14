# emd-finder

A small web app that finds exact-match domain (EMD) and partial-match domain (PMD) opportunities: give it seed keywords and it returns the keyword domains that are still available, ranked by how many people search for the keyword each month.

![The emd-finder pipeline: you enter seed keywords, TLDs and filters; six steps (discover, filter, volume, rank, candidates, availability) lead to a results table, a CSV and register links, and you register the domain.](docs/pipeline-diagram.png)

## How it works

1. **Discover**: expands the seeds into real search queries from Google Suggest.
2. **Filter**: drops informational queries (`how to`, `what is`, `tips`) before any credits are spent, and can keep only keywords with a local signal, such as a US city, a state or "near me".
3. **Volume**: fetches monthly search volume from Keywords Everywhere, with a 30-day disk cache so a keyword is never paid for twice.
4. **Rank**: keeps the most-searched keywords. Your own seeds always survive the cut.
5. **Candidates**: collapses each keyword into a domain name (`best laminate flooring` → `bestlaminateflooring`) and crosses it with the TLDs you picked.
6. **Availability**: checks each domain with a DNS lookup, then RDAP straight at the TLD's registry. Free and keyless.

Each result is marked `exact` (the domain is your seed), `partial` (it contains your seed) or `related`, and available domains get a register link. Results download as CSV.

"Skip keyword discovery" checks only the exact list you typed.

## Running it

```sh
pip install -r requirements.txt
cp .env.example .env                     # add your Keywords Everywhere API key
uvicorn app:app --port 6060 --reload     # http://localhost:6060
```

Keyword discovery is delegated to my `keyword-research` app on port 7070, which is not public yet. Until it is, use "Skip keyword discovery" to check your own list of keywords; that mode does not need it.

Without a Keywords Everywhere key the app still checks availability and skips search volume.

## Stack

Python, FastAPI, a single-page UI in vanilla JS, Google DNS-over-HTTPS and RDAP.

[CLAUDE.md](CLAUDE.md) has the full design notes: API routes, the filters' word lists, and why things are the way they are.
