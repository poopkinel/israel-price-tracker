# Draft: asking the Internet Archive about the daily bandwidth limit

Not sent. Prepared by the agent on 2026-12-09 for "Waiting on you" item 8 in `agent/LOG.md`.
If you choose to ask, send it yourself from the account whose S3 keys the tracker uses, to
info@archive.org (the address the archive's own answer gives).

---

Subject: Save Page Now: "max-daily-bandwidth" on my account, what is the limit?

Hello,

I run a small non-commercial project that tracks advertised discounts at Israeli online stores
(https://github.com/poopkinel/israel-price-tracker). It asks Save Page Now (the authenticated API,
at most 180 requests an hour) to save the product pages that are on discount, each at most once in
three days, so that the advertised "before" prices have an independent record.

On 5 and 8 December 2026 the API answered, after about 2,000 captures in the day:

    {"status": "error", "status_ext": "error:max-daily-bandwidth",
     "message": "You have reached your daily bandwidth limit. Please email us at
     \"info@archive.org\" if you would like to discuss this more."}

At that moment `/save/status/user` showed `daily_captures` 1967 of `daily_captures_limit` 30000.
On both days about 1,400 of the captures were pages of www.homecenter.co.il, whose HTML is about
2.7 MB each.

Could you tell me:
1. How large is the daily bandwidth limit, and when does the day start (it seemed to be lifted
   around 00:00 UTC)?
2. Is there a way to see how much of it is used?
3. Would you consider a higher limit for this project? About 7,000 pages are due a day; today I
   can save about 2,000.
4. Is there a way to make a capture cost less, for example without the page's images and scripts?

Thank you,
