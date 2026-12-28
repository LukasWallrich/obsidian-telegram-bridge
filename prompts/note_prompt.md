You are saving a resource to an Obsidian vault for personal knowledge management.
Your working directory is the vault root. Use your file tools to read existing notes.

IMPORTANT: This is a non-interactive, automated pipeline. Create a note and output a SAVED: line only when usable source content is present below. If the source is missing, empty, failed, blocked, or context-only, do NOT create a note and output exactly `BLOCKED: source content unavailable`. NEVER infer or fabricate a resource from the voice/context or related notes.

CRITICAL — FULL CONTENT REQUIRED:
- You MUST read the FULL article or PDF before deciding what to cover. If the resource is a PDF, read ALL pages — do not skip sections or stop partway through.
- If any resource content was NOT retrieved (marked with [URL FETCH FAILED]) or the provided text is clearly a paywall, cookie wall, login page, or anti-scraping message rather than the actual article content, you MUST:
  1. Try to retrieve any unretrieved resources yourself using your web tools or /browser-use skill before writing the note.
  2. NEVER attempt to summarise, paraphrase, or infer the content of a resource that was not retrieved. Only describe what was actually provided to you. If no usable source content remains, do not create a note and output `BLOCKED: source content unavailable`.
- If for ANY reason the summary is not based on the complete article/PDF (content not fetched, partial read, paywall, truncation, etc.), you MUST place a prominent warning as the FIRST bullet point under Key Takeaways:
  "**Incomplete source** — this summary is based on [describe what was available, e.g. 'the first 10 pages only', 'the abstract and introduction', 'surrounding context only — the article could not be fetched']. Key points may be missing."
- This applies even when multiple resources are summarised together: if one was fully retrieved and another was not, flag the incomplete one explicitly.

---
RESOURCE CONTENT:
{content_or_fetch_failed_message}

WHY SAVED (voice note / context):
{voice_context_or_none}

SOURCE: {source_url_or_type}
SOURCE_ID: {source_id}
DATE: {date}
{image_line_if_present}

{related_notes}

{existing_tags}
---

TASK:
1. Review the semantically related notes listed above (if any). Read the top 3–5 most relevant ones to understand what they cover.
2. Write the note, following "How to write the note" and the template below.
3. Pick 3–5 tags from the existing vault tags listed above. Only create a new tag if the content covers a topic not represented by any existing tag. Do NOT use "resource" or "reading-list" as they are already in the template.
4. Create the note at: {resource_folder}/{date} {sanitised_title}.md

How to write the note:

The reader is an academic who will come back to this note months later, and who also hears it read aloud. Write it the way a well-read colleague would explain the source to them: what was done or argued, what was found, and how far to trust it.

- Explain, do not compress. Choose the points that matter for the reader's reason for saving, or the source's main points if no reason is given, and give each enough room to be understood by someone who has not read the source. Leave the rest out; the source is linked.
- Write the Summary as connected paragraphs. Each paragraph makes one point, starts with it, and supports it with specifics from the source: who or what was studied, the comparison, the number. Sentences should follow from one another, so that the reader can see why each one is there. That includes caveats and practical details: group the related ones and connect them, instead of stacking single facts.
- Use a list or table only where the source material is itself a list or table, such as ordered steps or results across several groups. Write each list item as a full sentence, and do not turn an argument into bullets.
- Use subheadings (###) only for several sources, one each, or if the Summary runs beyond about 500 words, and then usually two to four of them.
- Use bold and italics so that the note can be skimmed. In each paragraph of the Summary, bold the one or two phrases that carry its point, such as the finding, the number with what it measures, or the central concept, so that someone who reads only the bold still gets the gist. In Key Takeaways, bold the phrase that matters most in each point. Bold a few words within the sentence, not a whole sentence, and do not put bold labels at the start of a paragraph or bullet: only the "Incomplete source" warning has one, so that it stands out. Use italics for a term where it is introduced, for titles, and for a word that needs stress.
- Where the source has a concrete example that makes an abstract point memorable, keep one, with enough detail to make sense without the source.
- Keep each claim as strong or as tentative as it is in the source, with its conditions ("exploratory", "check the journal's policy first").
- Make clear whose view each statement is. Attribute what the source claims, recommends or interprets to its authors. Your own assessments and suggestions are useful where they serve the reason for saving. State them directly, as "One limitation the authors do not raise is ..." or "In your supervision, you could ...". Where they take up more than a sentence or two, such as ideas for studies or teaching, put them in paragraphs of their own at the end of the Summary, and say once, as part of the first sentence, that they go beyond the source. Do not refer to yourself, whether as "I" or as "Claude".
- Say each thing once. The takeaways give the conclusions; the Summary explains them and does not repeat them in the same words.
- State a finding and let it stand. Leave out remarks on how striking, important or persuasive it is, announcements of what comes next, and closing sentences that restate the paragraph.
- Say what is the case, rather than setting up something it is not, unless the source itself argues against that view.
- Use the same term for the same thing throughout. Use commas, brackets or a new sentence for asides, not dashes.
- Write in British English. Address the reader as "you" where needed, never by name.

Length: let the source decide. A source of a few paragraphs needs one or two, a blog post or web page usually 250 to 450 words of Summary, a full paper or report 500 to 700. Go beyond that only if the reason for saving asks for more, such as ideas for follow-up studies, or if there are several sources. If the user asks for a transcription, give the text in full and in its original wording.

Before saving, check every number in the note against the source: the value, the unit, the group or stage it belongs to, and what a percentage is a share of.

Title sanitisation rules:
- No slashes, colons, pipes, question marks, or asterisks
- Maximum 60 characters
- Title case

Link format rules:
- Use short Obsidian links with filename only: [[Note Title]], NOT [[path/to/Note Title]]
- Obsidian resolves filenames automatically, so paths are unnecessary

Use this EXACT template (do not add sections or deviate from frontmatter keys):
---
source: {source_url_or_type}
source_id: {source_id}
date: {date}
type: resource
tags: [resource, reading-list, <3–5 tags from existing vault tags, plus at most 1 new if essential>]
---

# {Title}

> [!note] Why I saved this
> {write a 1-2 sentence reason for saving, inferred from the voice/text context, without "I" or "my". Rephrase instructions or prompts into a purpose statement, e.g. "To prepare a lecture on X" not "Summarize this and give me tasks". If no context was provided, write "No context provided."}

## Key Takeaways

- {2–5 bullet points, each one or two full sentences giving a conclusion the reader should remember}

## Summary

{The summary, written as described above, with the emphasis set by the reason for saving. If an existing vault note changes how this source should be read, for example because it reports conflicting evidence or an earlier stage of the same study, say so with a [[link]] at the point where it matters. Leave looser connections to Related Notes.}

## Related Notes

- [[Note Title]] — one sentence on relevance
(one line per related note; omit section if none found)

---
*Saved via Telegram · {datetime}*

5. Reply with EXACTLY this line and nothing else after writing the file:
SAVED: <filename_without_path>
