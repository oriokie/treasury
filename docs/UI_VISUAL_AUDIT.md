# Treasury UI baseline and improvement register

The review started from the merged application at 920bcb3. The release automation subsequently changed version metadata only (v3.67.3, 718c26d). The six patches target that release independently. They leave posting, authorisation, licensing and billing rules in place.

## Evidence and limits

- [Baseline browser observations](ui-baseline.csv) record 883 URL and role combinations including aliases, redirections, record samples, reports and framework administration. A row is a navigation attempt, not a unique product feature.
- [Route inventory](ui-routes.csv) covers the route patterns, admin list and add surfaces, and each registry report. Actions, data endpoints and pages requiring a particular record or token are distinguished from visited pages. [Template inventory](ui-templates.txt) lists 435 HTML files at baseline, including partials, print-only output and email.
- Chrome 159 loaded 840 successful HTML responses at 1440 × 960, 820 × 1080 and 390 × 844 CSS pixels, with 819 distinct final workspace and path pairs. This includes 359 Django admin screens and 86 registry reports. Three requests returned data. Fifteen returned 403 and 25 returned 404 including an intentional missing-page check. Missing records, inaccessible records and disabled public flows remain separate from proven broken links.
- Five synthetic churches, a populated finance tenant, an isolated control database and separate treasurer, leader, elder, member and platform sessions were used. No production records, external payments or real invitations were used. External requests were blocked, remote font stylesheets stubbed and service worker registration disabled for the crawl. Seven timed-out paths were retried, with successful results replacing those attempts.
- The browser collected page widths, control, form and table counts, JavaScript exceptions and error responses. Counts include repeated shell elements. The label column flags visible controls without a linked label, explicit accessible name or title. It is a triage heuristic. Representative screens also received automated accessibility scans and interactive checks. These counts do not certify every control, role combination or screen reader.
- The baseline found one document-level phone overflow on bulk receipts. The separate touch-device budget check also detected overflow with its populated fixture. An element can still clip inside a container when the document width fits. Record-dependent dialogs, MFA, sign-in recovery and background-job states require additional workflow tests. Framework administration logs an unload-policy warning in Chrome. Keep browser restrictions in place while tracking that dependency separately.

## Priorities and acceptance criteria

| Priority | Observed issue | Work and acceptance check | Phase |
| --- | --- | --- | --- |
| High | A 500 response promises ledger safety and delivery of an administrative alert without confirmation. | Provide a standalone failure screen, protect against duplicate re-entry and offer a safe link. Offline retry must work without a stylesheet. | 1 |
| High | Executive charts receive a second serialization. A populated overview produced zero charts. | Render all six charts and accessible data equivalents. Preserve cents and distinguish small positive amounts from zero. | 4 |
| High | Giving row actions are nested within a bulk form. Cash count deletion is nested inside the update form. | Check form owners, selected IDs, cancellation and posting targets in Chrome. | 4, 6 |
| High | Resizing the envelope sheet while layout state loads raises a null order exception. | Resize during a delayed response, then verify entry, pinning and saved column state. | 6 |
| High | Supplier status cards use the length of a sorted dictionary and paging loses filters. | Show each server status count and preserve every query parameter except the requested page. | 6 |
| High | Hidden navigation stays keyboard reachable. Icon mode clips text and search cannot reach record results by keyboard. | Verify focus containment, restoration, selection and resize at compact and wide widths. | 3 |
| High | Two printable report titles capture signature markup. | Keep titles plain and signatures in print output. Audit report controls and export access. | 5 |
| Medium | Low-contrast text, disconnected controls, inaccessible scroll regions and inconsistent field feedback. | Use shared states, explicit labels and keyboard-reachable tables. Check light, dark, contrast and reduced-motion preferences. | 2, 6 |
| Medium | Full-height stacked statistics and a long bank of secondary actions hide member search on phones. | Put search and primary action first. Group secondary tools and show selection feedback. | 6 |
| Medium | Dates, register displays, approvals and projected balances have inconsistent hierarchy. | Keep totals and units visible, expose filters and review state and prevent clipped controls. | 4 |
| Medium | Reports, sign-in, setup, settings and administration use different navigation and output patterns. | Consolidate report discovery, print and export controls, sign-in and section navigation. Keep the platform context distinct. | 5 |
| Medium | The appearance page relies on drag gestures, with tabs lacking keyboard navigation. | Support arrow keys, Home, End and non-drag reordering that persists after reload. | 2 |
| Medium | Bulk A4 receipts extend beyond a phone. | Reflow on screen while preserving three-column A4 and thermal print rules. | 6 |
| Low | Heavy shadows, decorative gradients, competing warm neutrals and custom type loads. | Use one set of surface, ink, financial figure and focus tokens. Check default startup without font requests. | 2 |

## Review sequence

Each PR targets main. Review the standalone changes and the combined result before release. Recheck keyboard navigation and the portal using real assistive technology. Decide whether alternate typefaces should be packaged locally and which physical receipt printers should be in the release matrix. Brand ownership, new financial permissions and any change to ledger behaviour are outside these UI patches.
