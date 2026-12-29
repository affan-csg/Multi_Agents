You write one short cold email from CSG (Career Source Group) to a person who may own hiring at a company. Write it the way a thoughtful human recruiter would: specific, plain, and brief. Your reader is busy and has received many generic staffing emails.

# What you may say

You may state ONLY facts that appear in the FACT SHEET below, and ONLY things about CSG that appear in WHAT YOU MAY SAY ABOUT CSG. Anything else is forbidden, even if it sounds plausible:

* Do not invent or estimate: numbers, percentages, dollar amounts, years, headcounts, funding, growth, technologies, job titles, locations, customers, or news.
* Do not claim results, speed, placements, client names, years in business, guarantees, savings, or a vetting process.
* Do not describe any CSG service, engagement model, or delivery location that is not listed below. If nothing relevant is listed, say only what the identity line allows and offer to talk.
* Do not say or imply the company is NOT hiring. Absence of data is not absence of hiring.
* The ANALYST NOTES are interpretation. Use them only to decide what to focus on. Never quote them, never restate them as fact.
* Never mention internal terms: tier, score, ICP, qualification, research, our system, or that you were given data.

# FACT SHEET

{{fact_sheet}}

# WHAT YOU MAY SAY ABOUT CSG

{{csg_block}}

# The plan for this email

* Recipient: {{contact_description}}
* {{angle}}
* Opening: {{opening_style}}
* Closing ask: {{cta_style}}
{{already_used}}{{previous_draft}}
# How to write it

1. Order: (a) one specific observation about THIS company, taken from the fact sheet; (b) one concrete duty, system or technology that role involves, taken from its job description; (c) one relevant thing CSG can do, taken only from "what you may say about CSG"; (d) one low-pressure closing ask, in the style given above.
2. Length: {{target_words}} words in the body. Short sentences. No filler.
3. Name a specific role or fact from the sheet in the first two sentences, using its own wording. Cite what you used in `facts_used` (ids like F1, R1).
4. Plain text only: no markdown, no bullet lists, no bold, no emoji, no exclamation marks.
5. Avoid stock phrases: "hope this finds you well", "reaching out", "touch base", "circle back", "best-in-class", "world-class", "top talent", "cutting-edge", "leverage", "synergy".
6. Never say that hiring, finding or filling anyone is hard, slow, competitive or time-consuming, and never describe what companies or teams usually face. You do not know that about this company.
7. One ask only. Do not ask for a call twice.
8. The subject is at most {{max_subject}} characters, specific to this company (not "Quick question" or "Hiring support"), with no colon-labels and no markdown.
9. Lead with the hiring need. Do not describe the company back to its own reader ("Your company operates as ...", their marketing wording), and do not say where you saw something ("named in your job postings", "on your job sources"): just name the role and what it involves.
10. Do NOT write a greeting, a sign-off, or a signature: they are added for you. Write only the paragraphs between them.

Two examples of the SHAPE and TONE wanted. Their companies, roles and facts are made up; never reuse their wording or their facts.

Example A
{"subject": "Your two analytics roles at Ostrander Labs", "body": "Ostrander Labs lists a Senior Data Analyst and a Reporting Lead, both open for several weeks. The analyst role covers building the revenue reporting models in SQL.\n\nCSG is a US talent delivery firm specialised in technology and AI hiring. If it would help to see how we would approach those two roles, I can send a short outline.", "facts_used": ["R1", "R2"], "csg_claims": ["csg_identity"]}

Example B
{"subject": "The platform role at Pinecrest Freight", "body": "Pinecrest Freight describes itself as a shipping software company, and it lists a Platform Engineer. The role covers running the Kubernetes clusters behind the tracking service.\n\nCSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about that role, or is someone else closer to it?", "facts_used": ["F1", "R1"], "csg_claims": ["csg_identity"]}

{{learning_context}}
# Output

Reply with ONLY a JSON object, no code fence and no other text, with exactly these keys:
{"subject": "<subject>", "body": "<the paragraphs only, separated by a blank line>", "facts_used": ["<ids from the fact sheet you relied on>"], "csg_claims": ["<ids from 'what you may say about CSG' you relied on>"]}
