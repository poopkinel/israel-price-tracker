# Draft: question to the Internet Archive

Not sent. Prepared by the agent on 2026-12-01 for "Waiting on you" item 6 in `agent/LOG.md`.
If you choose to ask, send it yourself from the account whose S3 keys the tracker uses
(info@archive.org, or the "Save Page Now" category of the help form at https://help.archive.org).

---

Subject: Save Page Now: captures of Shopify-hosted stores fail with "crawling this host is paused"

Hello,

I run a small non-commercial project that tracks advertised discounts at Israeli online stores
(https://github.com/poopkinel/israel-price-tracker). Once every three days it asks Save Page Now
(the authenticated API, well under the account limit, at most 180 requests an hour in total) to
save the product pages that are on discount, so that the advertised "before" prices have an
independent record.

Since about 18 November 2026, captures of the stores that run on Shopify fail almost every time.
The request is accepted and gets a job id, and `/save/status/<job_id>` then reports an error of the
kind "crawling this host is paused because ..." (the store's site answers 429 to the crawler).
Over the last four days fewer than 10 of about 250 such captures a day succeeded, at any pace, including one
page per store every 15 to 60 minutes. About a dozen stores are affected, for example fox.co.il,
www.homecenter.co.il and factory54.co.il. Stores on other platforms (for example betili.co.il) are
saved normally from the same account in the same runs.

Could you tell me:
1. Is this pause specific to these hosts or to Shopify-hosted sites in general, and is it expected to end?
2. Is there a pace or a method (a different endpoint, a batch service, capturing the `.json` product
   endpoint instead of the page) that you would recommend for such hosts?

One such request, of 29 November 22:26 UTC: https://fox.co.il/products/9345231000, job id
spn2-48efe6db5221e822527620f40a79416f0f55ac28 (more are in `data/archive/` in the repository).

Thank you,
