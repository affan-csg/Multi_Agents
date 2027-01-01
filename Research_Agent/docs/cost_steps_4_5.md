# Two more cost steps, and one that was not built (1 Jan 2027, off by default)

These follow `cost_steps_1_3.md` and aim at the amount actually billed: Google's 5,000 free searches a month
cover company discovery, so discovery stays with Google. Nothing here was run against the paid services yet.

| Step | Switch (service `multi-agents-research-worker`) | Calculated saving per 1,000 companies |
|---|---|---|
| 4 | `RESEARCH_V2_CITE_BY_NUMBER=true` | $9.95 after steps 1-3 ($11.99 without step 3) |
| 5 | `RESEARCH_V2_KEEP_SITE_ANSWERS=true` | under $0.20 after step 4; its point is fuller lists |

## Step 4: sources by number, answers on one line

Code: `src/csg/citations.py`, called where a reply is read (`research._interpret_response`).

Every page and search result Gemini reads is numbered, yet each fact it returned copied the whole address and the
JSON came indented. With the switch on it writes `"funding_source_url":7` and one line of JSON. The number is
turned back into the exact address before anything else sees the answer. Excerpts and evidence lists stay: the
earlier `RESEARCH_COMPACT_ANSWERS` trial dropped those and lost 15 verified facts.

* The same addresses are stored, and every evidence rule applies as before. An address given anyway is accepted.
* A number no source has is no source: the value is treated like one citing an address that was not returned.
* When the quoted sentence (five words or more) is not in the numbered source but is in another one the model was
  given, that other one is used. The quotation itself decides, so this cannot support a value nothing states.
* It covers the page reading, all searches with Exa/Serper, and both readings for leaders. Google Search requests
  have no numbered sources and are unchanged.
* A saved reply also stores the addresses its numbers stand for.

**How the saving was counted.** The 151 replies saved from the live run were rewritten in the new form and counted
with Google's public tokenizer. For the replies as they were it gave 306,895 tokens; Google billed 306,912. In the
new form they are 179,015. About $4.60 comes from the numbers and the rest from the single line. Whether Gemini
always keeps to one line can only be seen in a live run; if it never does, only the first part is saved.

**What only a live run can show:** whether Gemini names the right number as reliably as it copied addresses.

## Step 5: products, customers and partners the site already gave

Code: `src/csg/site_answers.py`. After the company's pages are read, these fields were usually searched for again.
In the live run the second answer was often the poorer one (twelve products from the site, four from the search),
but it was the one marked Verified: a search copy of a page counts as a source, our own copy of it did not.

* `products` and `customers` are judged on our own copy by the same rule a search result passes. What passes is
  accepted and not searched for. What does not is searched for as before. On the 31 saved sites 12 of 26 product
  lists and 4 of 16 customer lists passed.
* `partnerships` with a sentence that is on the page are not asked for again. They stay Unverified, as they were:
  a search never verified one in the live run (0 of 16).
* `services` are still searched for, because the search verified 2 of 24. Leaving out all four fields without this
  check would have lost 9 verified facts in 40 companies.
* None of these fields is read by scoring.

## Not built here: holding back the second Exa search for leaders

**Built since, with the check described below: see `serper_discovery.md`, step 7.**

It would save about $4.90 per 1,000, but it cannot be shown to leave scores alone. In the live run the headcount,
which is a scoring input, rested only on pages Exa returned for 21 of 40 companies, 9 of the 12 in Tier A-C, nearly
all LinkedIn company pages. The record does not say which of the three Exa searches returned them.

A check that settles it needs no Gemini: make the three Exa searches for the same 40 companies and see whether the
second leader search is ever the only one to return the page a headcount, headquarters or funding value came from
(120 searches, $0.84 of Exa credit). Only if it never is should the search be held back.

## Offline comparison, the same 40 companies, both switches on

Search results and answers were made up from our own stored evidence, with every address written as a number. This
shows that nothing is lost between the answer and the stored company, not what the real model would answer.

| | Today | Both switches |
|---|---|---|
| Tiers unchanged | 40 of 40 | 40 of 40 |
| Leaders held | 160 | 160, the same people |
| Headquarters, headcount, funding, revenue, industry, description | | the same for all 40 |
| Fields with a value | 1,042 | 1,042 |
| Verified facts | 341 | 345 |

Three product and two customer lists became Verified. One partnership no longer is: its value stays, but the search
that would have confirmed it is not made. Two companies listed one published headcount fewer beside the value (the
value itself is the same); both also did in a repeat with the switches off, because result pages are opened live and
one may not answer. With the switches off, 212 requests and page fingerprints built from the
40 saved companies are identical to the version before.

## All five steps together: what the projection says and leaves out

Recalculated company by company from the usage rows and saved replies of the live run of 1 January. Every one of its
170 Gemini rows equals its own tokens times the price list, and the rows add up to the $5.6956 of the run.

| Per 1,000 companies | List price | If Google's 5,000 free searches a month apply |
|---|---|---|
| The live run | $142.4 | $115.4 |
| after steps 1-3 | $124.3 | $97.4 |
| after steps 4 and 5 | **$114.2** | **$87.2** |

**These figures are for runs like that one, made before headquarters were checked: 10 of its 40 companies were outside
the region.** The headquarters check is on by default in the same release, and looking for replacements costs money:

| With the headquarters check, per 1,000 companies in the region | List price | If the free searches apply |
|---|---|---|
| One search round is enough (as in the offline replay of that run) | $120 to $122 | $93 to $95 |
| A second search round is needed | $151 to $154 | $97 to $100 |
| The same with the five steps off | $150 to $186 | $123 to $132 |
| Without the check, the live run's cost shared over its companies in the region, steps on | $152 | $116 |

The look-ups are taken at $0.22 to $0.28 per 40 companies (the replay) and up to $0.40 with a second round. Google
searches come to 1,925 per 1,000 companies with one round and 3,850 with two, so 5,000 free ones would cover about
2,600 or 1,300 companies a month.

What would move the figures: a Flex request that is not served in time is asked again at the full price; if Gemini
does not keep to one line, step 4 saves $4.60 at most instead of $9.95; and a region with fewer Tier D companies saves
less in step 3. None of it has been measured in a live run.

### Offline check of all five together

The 40 companies of 30 December, with made-up search results from our own stored evidence, against today's behaviour:

| | Today | All five on |
|---|---|---|
| Tiers | 10 B, 2 C, 28 D | the same for all 40 |
| Core facts (headquarters, headcount, funding and the like) | | the same for all 40 |
| Leaders, Tier B and C | 51 | 51 |
| Leaders, Tier D | 109 | 82 (step 3 no longer looks for them) |
| Verified facts, Tier B and C | 111 | 111 (2 lost, 2 gained) |
| Verified facts, Tier D | 230 | 228 (5 lost, 3 gained) |
| Provider searches | 754 | 702 |

A fact that is "lost" here keeps its value and is shown as Unverified. It shows what the code does with an answer, not
how well Gemini answers or what a live search returns.

## Switching them on

One at a time, after steps 1-3, with a small run after each. For step 4 compare the output tokens per company, the
verified facts and `values_without_a_result` in each company's `_v2.search_provider`. Removing the variable restores today's
behaviour; no database change is involved.
