# specs/

Saved **launch specs** land here as local files (and later, their post-run result
reports). The idea-baker bakes an idea into a clean spec; the baker helper (a later
package) saves it here as `<slug>.yaml`. A result report for a run is saved
alongside as `<slug>.result.yaml`.

See `../spec_schema.md` for the launch-spec contract.

Nothing but generated specs/results belongs here. `.gitkeep` keeps the folder in
git while it is empty.
