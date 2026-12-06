{
  lib,
  buildPythonApplication,
  hatchling,
  aiohttp,
  maxminddb,
  multidict,
  pyjwt,
  yarl,
  pytestCheckHook,
  pytest-asyncio,
}:
buildPythonApplication {
  pname = "livekit-sfu-router";
  version = (lib.importTOML ./pyproject.toml).project.version;
  pyproject = true;

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./README.md
      ./LICENSE
      ./src
      ./tests
    ];
  };

  build-system = [ hatchling ];
  dependencies = [ aiohttp maxminddb multidict pyjwt yarl ];
  nativeCheckInputs = [ pytestCheckHook pytest-asyncio ];
  pythonImportsCheck = [ "livekit_sfu_router" ];
  __darwinAllowLocalNetworking = true;

  meta = {
    description = "MatrixRTC token router for independent regional LiveKit SFUs";
    homepage = "https://github.com/mindroom-ai/livekit-sfu-router";
    license = lib.licenses.mit;
    mainProgram = "livekit-sfu-router";
  };
}
