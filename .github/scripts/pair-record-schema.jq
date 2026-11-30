def sha: type == "string" and test("^[0-9a-f]{40}$");
def digest: type == "string" and test("^sha256:[0-9a-f]{64}$");
def entry($image):
  type == "object" and keys == ["digest", "image", "revision"] and
  .image == $image and (.digest | digest) and (.revision | sha);

type == "object" and
keys == ["accounts", "keycloak", "revision", "run", "version"] and
(.revision | sha) and
(.version | type == "string" and test("^[0-9][0-9a-zA-Z._-]*$")) and
(.run | type == "number" and . >= 1 and . == floor) and
(.accounts | entry("ghcr.io/thunderbird/thunderbird-accounts")) and
(.keycloak | entry("ghcr.io/thunderbird/thunderbird-accounts-keycloak"))
