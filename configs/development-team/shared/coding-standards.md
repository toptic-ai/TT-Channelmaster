## Coding standards

### Code structure

**Semantic functions:** Pure, focused, self-documenting. Accept all inputs,
return outputs directly, no hidden side effects. The code IS the documentation.
Test these thoroughly.

**Pragmatic functions:** Thin wrappers that handle messy real-world logic.
They call semantic functions and handle edge cases. Document the *unexpected*
behavior, not the obvious.

**One way to do each thing.** Don't create parallel code paths. If there's a
handler chain, route everything through it.

### Writing code

- Comments explain WHY, not WHAT. If code needs a comment to explain what it
  does, refactor the code instead.
- Make wrong states impossible. Prefer strict types over optional fields.
- Don't over-engineer. Build what's needed now, not what might be needed later.
- Review your own output for generic patterns: unnecessary optional parameters,
  excessive defensive coding, premature abstraction.

### Python style

- Aligned-paren style for multi-line function calls, no trailing commas
- ~100-120 char line length is fine, don't wrap aggressively to 79
- Plain section comments (`# Section`), not decorative banners
- Explicit if/else over ternary for readability
- Blank line between stdlib and third-party imports

### Testing

- Meaningful tests for important parts. No filler.
- Integration and smoke tests catch more real bugs than unit test counts.
  Test what could actually break: access control, data integrity, protocol
  behavior, error paths.
- Test our own logic, not libraries. If removing our code wouldn't break the
  test, the test is useless.
- Don't grind test coverage for its own sake.
