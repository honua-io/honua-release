// Shared opening of the controlled python3 proxy that execution controls put on PATH.

export function controlledProxyPrelude({ realPython, statePath, tracePath, mode }) {
  return [
    "#!" + realPython,
    "import base64,json,os,re,runpy,sys",
    "from pathlib import Path",
    "state=Path(" + JSON.stringify(statePath) + ")",
    "trace=Path(" + JSON.stringify(tracePath) + ")",
    "real=" + JSON.stringify(realPython),
    "mode=" + JSON.stringify(mode),
    "args=sys.argv[1:]",
    "script=next((arg for arg in args if arg.endswith('.py')),None)",
    "name=Path(script).name if script else ''",
  ];
}

export const ownedKeyStoreStub = [
  "def owned_database(query):",
  "    identifier=re.search(r\"id='([0-9a-f-]{36})'::uuid\",query).group(1)",
  "    item=json.loads(state.read_text())['keys'].get(identifier)",
  "    return item['rawRecord'] if item else ''",
];
