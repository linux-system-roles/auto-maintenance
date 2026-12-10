# AGENTS.md

build_docs.sh builds a role's README.md and self-contained README.html from
meta/argument_specs.yml. The tox-lsr `build-docs` environment downloads and
runs these scripts against roles converted to building docs from arg specs,
so changes here affect many roles' next builds.

html_to_singlefile.py and fixup_role_html.py do targeted regex substitutions
on Sphinx/antsibull-generated HTML - deliberately not general HTML/CSS
parsers (parse-and-reserializing would reorder attributes and bloat diffs).
Verified input properties: the mapped icon-font glyphs (FA_GLYPH_SUBSTITUTES)
appear only as raw PUA characters or lowercase "\f0xx" escapes in
double-quoted content values; attribute values are entity-escaped; no
zero-padded/uppercase escapes, escaped-backslash chains, or pre-existing
<style> blocks. Fix bugs that occur in this real output; do not harden for
hypothetical inputs the pipeline never generates - keep the code concise.

Conventions:

- Runs with --drop-scripts --standalone --drop-fonts. Dropped icon glyphs are
  replaced with builtin characters via FA_GLYPH_SUBSTITUTES; never inline a
  font for a handful of icons.
- README.md must stay pure ASCII (linters reject more).
- Lint before pushing (tox -e black,flake8,pylint); verify by running
  build_docs.sh on a converted role and byte-comparing the outputs.
