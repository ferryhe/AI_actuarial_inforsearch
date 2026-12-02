# Report material relationships

A material is a reader view over original files. A confirmed report can use the local PDF as its reading entry while both the PDF and its introduction keep their own URL, Markdown, operations and collection history.

## Reader and file APIs

- Use GET /api/files?view=materials for material totals and pagination. The response adds material_key and material_first_seen to each selected original. Existing ordering fields remain available.
- GET /api/files continues to enumerate original file URLs. Snapshot, intake-window and deleted-file queries use the original view. The database page offers a switch to original files for selection and management.
- GET /api/files/detail continues to resolve an original URL to its current local version. Material links appear only for a matched current version. The original Markdown endpoint and all actions continue to use that URL.
- When the PDF and the introduction archive are both unavailable, the material can open the introduction if its current bound version has verified Markdown and the reader has Markdown access.
- A readable PDF can link back to the same verified introduction when its HTML archive is unavailable and the reader can open its Markdown. Material verification uses the same configured original paths and permitted directory as preview or download, with an additional checksum check.

## Collection and replay

Apply Content Hub migration 8 and application migration 9 through their existing migration procedures before running relationship sync. The collector saves each link occurrence before URL deduplication by reading the archived HTML. It verifies the exact URL, bytes and Hub version of a target fetched after the source page within the same resumable discovery frontier. Title, link and PDF evidence must establish a primary relationship before it can combine reader entries. Translations, compilation parts and other references keep their own records. A verified PDF's own language declaration takes precedence for the file's language. A translation with an English cover remains separate. A disagreement with the link's explicit language stays pending. The file language is recorded only when it is declared.

Attachment evidence covers the main content or its separate article regions. An introduction link and a related reference can share a target and label while keeping their distinct roles on the original details.

Live discovery and archived evidence resolve relative links using the page's valid HTML base. Download requests follow the existing site scope and request budget. An explicitly typed PDF anchor or a PDF object, iframe, or embed in an official report page's main content enters the same queue, including extensionless download URLs. A download attribute with a PDF filename is another explicit declaration. Its anchor positions and filename remain available in historical inspection, even before the byte identity is confirmed. The collector verifies that the response contains PDF bytes and preserves each element's position.

A fetch recorded before its source page, without reliable ordering, or in a separate frontier can preserve its candidate SHA and queue the saved source for re-verification. A fresh paired observation or the archived proof below can update the relationship. A result with only a matching URL keeps its pending status.

When one page has competing primary candidates, collection keeps the decision pending until the other candidate has been checked. If a candidate still cannot be fetched after the current round's retries, the link retains its error and schedules a fresh paired check in a later round. A verified HTML response can rule that candidate out. Two verified candidates with different versions stay pending.

An updated introduction can temporarily have its own key during a failed fetch. When it verifies the same exact body as an earlier introduction at the same URL, the original material key is reused and the temporary key is recorded as an alias. When the earlier official introduction was already grouped and its body was still missing, a verified contact-only edit can continue that group if both archived pages have the same title, language, report content, and single possible body URL. The introduction versions keep their separate observations. The PDF joins only after a new paired byte check. A different PDF discovered after the group has already verified a body stays pending.

Each target stores its own contiguous projection revision and verifies replayed revisions. Each sync also retries the target's undelivered local bindings using its current original and checksum. A conflicting local claim stays pending and appears in the target result while other revisions advance. The target's pending_bindings list identifies existing originals by URL, SHA, expected version and local first-seen date. A pending check or an original that cannot be verified is stated separately. When an existing original has a different SHA at the same URL and its version is unrecognized, the entry uses `local_version_unrecognized`. The observed_sha256 and first_seen fields describe the current site original. The sha256 and version_id fields identify the Hub version awaited by that site. Originals that have yet to arrive do not appear in that list, and successful verification clears the entry on the next sync. The material date uses known version intake evidence. An unknown date does not reuse the URL's old timestamp. On an interrupted or deferred sync, run python -m ai_actuarial.local_collection_runtime sync-materials --config PATH --json again. An absent target leaves the other target able to advance. Relationship operations update only their own tables.

An original being replaced at the same URL can retain exact earlier-version evidence for an association that arrives later. A reported conflict includes the expected identity and the observed URL and SHA when another local original claimed the expected version ID.

A conflicting local version contributes no date to its proposed material. A matching Hub receipt and verified local bytes can repair the version binding. An old URL date whose version identity was disputed requires independent evidence before it can be used.

A blob first seen after its URL does not inherit the earlier URL date. A same-URL replacement records the previous and replacement SHA even when the site has no Hub version for the previous original. A blob shared by another URL provides no arrival date for the replaced URL. A separately verified version date remains usable. A native delivery records the time when the URL first receives original bytes or those bytes change. Refreshing Markdown or metadata for the same bytes leaves the proven arrival date or its unknown status in place.

## Historical evidence

Preview with python -m ai_actuarial.local_collection_runtime backfill-materials --config PATH --json. Results contain matched, missing, pending and unavailable_pages. Use --after-version with next_after_version until has_more is false. Add --apply to persist the bounded result, then run sync-materials. Re-applying the same evidence is idempotent.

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
