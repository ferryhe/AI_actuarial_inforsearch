# Report material relationships

A material is a reader view over original files. A confirmed report can use the local PDF as its reading entry while both the PDF and its introduction keep their own URL, Markdown, operations and collection history.

## Reader and file APIs

- Use GET /api/files?view=materials for material totals and pagination. The response adds material_key, material_first_seen and publication_date to each selected original. The material date uses verified evidence for the report and language version. A keyword that only matches the introduction returns the introduction URL with the material's date.
- GET /api/files continues to enumerate original file URLs. Snapshot, intake-window and deleted-file queries use the original view. The database page offers a switch to original files for selection and management.
- GET /api/files/detail continues to resolve an original URL to its current local version. Material links appear only for a matched current version. The original Markdown endpoint and all actions continue to use that URL.
- The current introduction and its confirmed primary report and translations link to one another. Each navigation link uses the receiving site's exact visible original. Translations keep their own list entries, dates, Markdown and citations.
- When the PDF and the introduction archive are both unavailable, the material can open the introduction if its current bound version has verified Markdown and the reader has Markdown access.
- A readable PDF can link back to the same verified introduction when its HTML archive is unavailable and the reader can open its Markdown. Material verification uses the same configured original paths and permitted directory as preview or download, with an additional checksum check.

The default material order is original publication date descending. Dates keep their ISO year, month or day precision. In descending order, an unspecified month follows the known months in its year, and an unspecified day follows the known days in its month. Ascending order reverses the relationship. Both directions put pending or missing dates last and use the stable material key for ties. The publication_date field is null when the date is pending.

```text
GET /api/files?view=materials&limit=20&offset=0
GET /api/files?view=materials&order_by=publication_date&order_dir=asc&limit=20&offset=20
GET /api/files?view=materials&order_by=first_seen&order_dir=desc
GET /api/files?view=materials&order_by=last_seen&order_dir=desc
GET /api/files
GET /api/files?snapshot_id=SNAPSHOT_ID
GET /api/files?first_seen_from=2026-11-30T00:00:00Z&first_seen_before=2026-12-01T00:00:00Z
```

The database uses the same defaults, including its Latest Materials and Recently Collected links. Applying publication order to the original files API or export preserves each URL's stored published_time. The original files API supplies the separate verified publication_date when requested with publication order. A snapshot uses published member order and the recorded member first_seen by default. Existing explicit first_seen and last_seen links still select those orders. An intake-day range uses a half-open interval and lists the original URLs with first_seen inside it. Weekly package membership, recommendations, and the source calendar continue to use their established inputs.

The assistant's most recent publications use verified original dates. A seven-day publication request covers seven UTC calendar dates up to and including today and uses day-precision evidence. A seven-day first-collection request uses the rolling UTC first_seen timestamps.

## Collection and replay

Apply Content Hub migration 8 and application migration 9 through their existing migration procedures before running relationship sync. The collector saves each link occurrence before URL deduplication by reading the archived HTML. It verifies the exact URL, bytes and Hub version of a target fetched after the source page within the same resumable discovery frontier. Title, link and PDF evidence must establish a primary relationship before it can combine reader entries. Translations, compilation parts and other references keep their own records. A verified PDF's own language declaration takes precedence for the file's language. A translation with an English cover remains separate. A disagreement with the link's explicit language stays pending. The file language is recorded only when it is declared.

Attachment evidence covers the main content or its separate article regions. An introduction link and a related reference can share a target and label while keeping their distinct roles on the original details.

Live discovery and archived evidence resolve relative links using the page's valid HTML base. Download requests follow the existing site scope and request budget. An explicitly typed PDF anchor or a PDF object, iframe, or embed in an official report page's main content enters the same queue, including extensionless download URLs. A download attribute with a PDF filename is another explicit declaration. Its anchor positions and filename remain available in historical inspection, even before the byte identity is confirmed. The collector verifies that the response contains PDF bytes and preserves each element's position.

A fetch recorded before its source page, without reliable ordering, or in a separate frontier can preserve its candidate SHA and queue the saved source for re-verification. A fresh paired observation or the archived proof below can update the relationship. A result with only a matching URL keeps its pending status.

When one page has competing primary candidates, collection keeps the decision pending until the other candidate has been checked. If a candidate still cannot be fetched after the current round's retries, the link retains its error and schedules a fresh paired check in a later round. A verified HTML response can rule that candidate out. Two verified candidates with different versions stay pending.

An updated introduction can temporarily have its own key during a failed fetch. When it verifies the same exact body as an earlier introduction at the same URL, the original material key is reused and the temporary key is recorded as an alias. When the earlier official introduction was already grouped and its body was still missing, a verified contact-only edit can continue that group if both archived pages have the same title, language, report content, and single possible body URL. The introduction versions keep their separate observations. The PDF joins only after a new paired byte check. A different PDF discovered after the group has already verified a body stays pending.

On the daily collector, a new version can reuse a verified pair from the same introduction URL after its substantive main text, title, language and attachment roles and addresses agree. The collector checks the current Hub version and SHA of the archived PDF, then runs its PDF and role validation again. Translation reuse also requires a matching report title on the cover or a reviewed exact pair. The new evidence references the previous evidence key. An observed failure, another payload at the same address, or a replacement address for the same reader action requires a new review. CIA publication-download labels are matched to their English and French page scopes. The collector requests the published address and recognizes equivalent query orders only for the independently verified English and French pairs.

Each target stores its own contiguous projection revision and verifies replayed revisions. Each sync also retries the target's undelivered local bindings using its current original and checksum. A conflicting local claim stays pending and appears in the target result while other revisions advance. The target's pending_bindings list identifies existing originals by URL, SHA, expected version and local first-seen date. A pending check or an original that cannot be verified is stated separately. When an existing original has a different SHA at the same URL and its version is unrecognized, the entry uses `local_version_unrecognized`. The observed_sha256 and first_seen fields describe the current site original. The sha256 and version_id fields identify the Hub version awaited by that site. Originals that have yet to arrive do not appear in that list, and successful verification clears the entry on the next sync. The material date uses known version intake evidence. An unknown date does not reuse the URL's old timestamp. On an interrupted or deferred sync, run python -m ai_actuarial.local_collection_runtime sync-materials --config PATH --json again. An absent target leaves the other target able to advance. Relationship operations update only their own tables.

An original being replaced at the same URL can retain exact earlier-version evidence for an association that arrives later. A reported conflict includes the expected identity and the observed URL and SHA when another local original claimed the expected version ID.

A conflicting local version contributes no date to its proposed material. A matching Hub receipt and verified local bytes can repair the version binding. An old URL date whose version identity was disputed requires independent evidence before it can be used.

A blob first seen after its URL does not inherit the earlier URL date. A same-URL replacement records the previous and replacement SHA even when the site has no Hub version for the previous original. A blob shared by another URL provides no arrival date for the replaced URL. A separately verified version date remains usable. A native delivery records the time when the URL first receives original bytes or those bytes change. Refreshing Markdown or metadata for the same bytes leaves the proven arrival date or its unknown status in place.

## Historical evidence

Preview with python -m ai_actuarial.local_collection_runtime backfill-materials --config PATH --json. Results contain matched, missing, pending and unavailable_pages. Use --after-version with next_after_version until has_more is false. Add --apply to persist the bounded result, then run sync-materials. Re-applying the same evidence is idempotent.

Run the read-only inventory and carry forward its `through_version` and `next_after_version` until `has_more` is false. The output identifies exact current and historical Hub source and target versions, missing current edges and superseded targets. Compare the reported current Hub identities against each serving site's own visible versions.

~~~text
python -m ai_actuarial.local_collection_runtime inventory-materials --config PATH --json
python -m ai_actuarial.local_collection_runtime inventory-materials --config PATH --after-version CURSOR --through-version HIGH_WATER --json
python -m ai_actuarial.local_collection_runtime backfill-materials --config PATH --version-id ID --evidence EVIDENCE --json
python -m ai_actuarial.local_collection_runtime backfill-materials --config PATH --version-id ID --evidence EVIDENCE --expect-preview REVIEWED_PREVIEW --apply --json
python -m ai_actuarial.local_collection_runtime sync-materials --config PATH --json
~~~

Repeat `--version-id` for a reviewed batch of up to 100 exact source versions. Store the preview JSON and review each proposed source, download, hash, cover and role before applying. Selected apply requires the reviewed source and target versions to remain current in the Hub through the write. Older exact originals remain available for a historical preview. A missing or unproven candidate stays pending. Each site advances its own projection cursor and can resume independently after an interruption.

To roll back the code deployment, restore the prior collector and site releases through the existing release procedure. This freezes new revalidation and quality collection while preserving original files, immutable evidence and any verified projections already delivered. Keep the per-site sync cursors and receipt history. If an individual association later proves wrong, confirm the exact source and target identities on both sites before approving an evidence correction.

For a known historical target, supply --evidence PATH with this shape. Use a trusted receipt or independently verified source record for provenance.

    {
      "schema_version": 1,
      "pages": [
        {
          "url": "https://publisher.example/report/",
          "sha256": "<archived HTML SHA-256>",
          "targets": [
            {
              "target_url": "https://publisher.example/download",
              "resolved_url": "https://publisher.example/report.pdf",
              "sha256": "<verified response SHA-256>",
              "provenance": "<saved paired-fetch receipt or signed review reference>"
            }
          ]
        }
      ]
    }

Use the URL as observed in the HTML for target_url and the exact archived Hub URL for resolved_url. The two SHA-256 values bind the original page bytes and the received target bytes. The archive reader leaves a link with only a URL match pending. If other same-title body candidates remain unverified, one paired receipt is insufficient to combine the originals. Preview and apply make the same decision. Each page of results also reports supplied evidence that cannot match its archived source version or any anchor on that version. A source URL without any archive is reported on the final page.

Historical page canonical checks recognize the known site host aliases used by live collection. Archive lookup requires the exact stored source and target URLs and SHA-256 values.

Use python -m ai_actuarial.local_collection_runtime read-material-original --config PATH --version-id ID --sha256 HASH --json to audit a specific version and its Markdown checksum. The optional --output-original and --output-markdown flags write to new paths. An unavailable original keeps its archived version information and any saved Markdown. A citation with exact version evidence supplies the same version identifier and raw checksum. Published Standard and Ready citations can recover an exact version at lookup using the chunk's original URL, full text and verified version evidence. An old Standard entry without a saved proof can recover a version when its legacy chunk ID and text match the saved chunk, the text is the entire verified Markdown, and the site can verify the original bytes and an unambiguous Hub binding predating the chunk. Before a current URL is replaced, the site retains any already verified version evidence for its published chunk sets. The lookup is read-only and uses the saved proof to cite the old version after replacement. It also checks any known Hub identity before returning a saved version. A conflicting version is omitted while the citation keeps its original URL and quote. This does not require rebuilding either index.

## Original publication dates

Apply Hub migration 9 and application migration 10 to receive date evidence. The Hub captures evidence from the archived HTML or PDF before Markdown conversion. The serving site verifies the checksum and re-extracts the saved evidence from its own copy of the original. Dates use the source's year, month, or day precision. The archive reader and file-detail API return original evidence. The material list can also use a webpage statement that explicitly dates the same report and language version when the page and PDF relationship is confirmed. Its evidence names both versions. Markdown excerpts retain their own version and checksum.

The public API includes the original's version ID and evidence location. The archive and authorized API views also include the raw checksum.

The byline ends before the article's secondary sections. A visible revision label determines the meaning of its machine-readable time value. The evidence retains the visible label and the original time attribute with their locations. When their dates conflict, both remain available for review. A saved Markdown quote can support the original date when it quotes the current document's opening title or date byline. Quotes in references or about another report stay in the Markdown while the original date remains pending unless other evidence confirms it.

When observations store more than one title for the same original, capture and backfill check the titles against the original page or cover. Multiple distinct matching titles remain under review. A self-referencing Open Graph URL can verify a page with a matching main headline and no canonical declaration. Conflicting page references remain under review. A citation date applies to the webpage only if its bibliographic title matches and its references also refer to that page.

Structured JSON-LD and Microdata can describe an introduction page and a separate Report. A Report can use the same landing URL as its introduction and still describe a separate work. Its date applies to the material through a confirmed body version. If the subject declares another URL, that URL must match the confirmed original. A shared landing URL alone cannot identify which of several unresolved reports the date belongs to. An HTML Markdown quote that explicitly dates a report also leaves the introduction's own date unconfirmed unless the introduction has independent evidence. For a PDF cover with an explicit date label and value on adjacent lines, the report records both original lines, their locations and the date precision.

If a same-URL Report date has no confirmed subject and disagrees with an independent page date, review records retain the report claim while the page uses its own evidence. A matching publication date only confirms that specific claim. An independent page date must match the claim's value and semantic, including revision dates. A same-language PDF link, named download, or embedded PDF in the body can also leave that report claim unconfirmed when the page has no independent date. The shared URL cannot assign the claim to a PDF. A standalone HTML report can still establish its own publication. A report declared directly as the verified page's `mainEntity` keeps its original JSON location and must identify the exact linked PDF. Multiple reports in that position remain under review. On a PDF cover, a conference or presentation statement, including a forthcoming presentation, prevents a neighboring unlabeled month on either side from establishing publication. An explicitly labelled publication date can still be verified.

When a verified HTML date slot has visible text and a machine-readable value, the review keeps both original excerpts and locations if the dates conflict. A numeric date, including one separated by dots, stays under review if its day and month order is uncertain. The review preserves its original text, its day precision, and the machine evidence. The same check applies to a clear publication label in the archived HTML byline or on a confirmed PDF cover. An explicit date property and a visible label preserve each claim's semantics and subject. A typed webpage value does not date the linked report. If the machine subject is uncertain, the original attribute remains available for review. A nearby date label takes precedence over a reused CSS class. Inline layout wrappers can connect the label and date within one byline. Other dates, separate entities, paragraph boundaries, navigation and quotes do not supply that label. A labelled event date does not become publication evidence because its webpage styling matches a publication byline. If a date property contradicts an event label, the original label and property value remain available for review. An adjacent activity label can omit punctuation when its boundary is clear in an inline element or a text node. The evidence keeps the label and its location separately from the visible byline and the attribute. Separate publication evidence can still verify the publication date. A visible date with a clear byline label can verify publication even when the time element has no datetime attribute. Date properties on HTML data elements read the value attribute and use the same evidence and disagreement checks. The normalized visible value is null until the order can be verified. For a report claim already tied to a PDF, the review record also identifies the target version.

Run the local flow commands against the intended copies.

```text
python -m ai_actuarial.local_collection_runtime backfill-dates --config PATH --version-id ID --json
python -m ai_actuarial.local_collection_runtime backfill-dates --config PATH --version-id ID --apply --json
python -m ai_actuarial.local_collection_runtime sync-dates --config PATH --json
python -m ai_actuarial.local_collection_runtime shadow-weekly-dates --snapshot-id ID --json
```

Preview is read-only. Repeat `--version-id` for an explicit selection of up to 100 originals, or pass `--limit` and continue with the response's `next_after_version` as `--after-version`. The output includes the original's SHA-256, date semantics, excerpts and pending reasons. Re-applying the same page adds no event. Run `sync-dates` again after an interruption to resume from each site's own cursor. The command returns 2 if a site fails and 3 if the bounded run leaves events to deliver. Its JSON includes each site's last confirmed cursor when available. Manual date reviews do not affect delivery status. A delivered event can remain pending while the site waits for verifiable original bytes. For a site's complete review list, pass its `pending_dates_next_after_version` back with `sync-dates --pending-after-version`. Continue while that cursor is present, including pages without pending dates. Each page covers up to 100 original versions.

The site reports original date issues and marks a separate entry with `scope: material` when linked original evidence conflicts at the material level. The material view uses the date of its confirmed body when a temporarily unreadable PDF makes the introduction the reading entry. The introduction's own publication date remains independent. An unconfirmed or ambiguous body or relationship leaves the material date pending.
Both Hub and site review pages identify publication, revision, and document version conflicts by their date semantics and preserve the precision of each conflicting statement.
Both review pages also list report claims whose attached body version is unconfirmed. They keep the source version, precise excerpt and location even when the page and PDF dates are already verified. A later confirmed relationship resolves a claim only when it establishes one exact body version. Repeating review refreshes the result without writing a new date event.

Run `shadow-weekly-dates` with the local site's `DATABASE_URL` and `DATA_DIR`. It compares the frozen membership and each site's recorded first-seen times with the date evidence tied to those versions. Each new snapshot freezes the then-current original and the date result for every member, including when all date events are delayed. Its URL first-seen time stays intact. `--bindings` optionally accepts a JSON array of `{ "url", "version_id", "sha256" }` records to corroborate archived membership. When an old relayed package carries the publishing site's first-seen time, include that member's frozen `snapshot_first_seen`. An old URL-only member stays pending if more than one version could have been available when the snapshot was produced. The command returns both first-seen times and leaves the historical publication intact.

For a legacy original without a saved version, date delivery can establish a site version and arrival when the complete Hub archive identifies exactly one version at that URL, the site's archived bytes match its SHA-256, and the site can verify its own recorded arrival. An exact metadata-only record can use that verified arrival. Later receipt of the same exact version keeps that site's earliest confirmed arrival. Other versions or an uncertain arrival leave old URL-only membership under review.

New snapshots retain a fingerprint of each original, including when its Hub version is pending. The shadow can use a subsequently verified version that matches that fingerprint and has a confirmed site arrival. Published dates remain as recorded at generation. The fingerprint travels with the snapshot without exposing the raw checksum.

The shadow uses the saved version of an introduction page when the snapshot includes it. For an introduction outside the membership, it checks which exact version the site can prove existed at snapshot generation. Evidence received later for an eligible version can improve the shadow.
The shadow also retains exact Markdown evidence saved with the member's original version. Before an application write replaces a legacy date input, the site keeps its existing public date decision separately from the published bundle.

For a scan or a PDF with an empty text layer, check the visible cover or an official publisher record. For a failed PDF read, recover or verify the original bytes first. For conflicting dates or an unconfirmed language version, check the publisher's statement about that exact version before confirming a publication date.
