// Count one OGC API Features collection with the installed @honua/sdk-js client: argv stack origin and collection id.
import { HonuaClient } from "@honua/sdk-js";

const PAGE_LIMIT = 1000;
const [origin, collectionId] = process.argv.slice(2);
const client = new HonuaClient({ baseUrl: origin, apiKey: process.env.HONUA_GATE_STACK_KEY });
const page = await client.listOgcItems({ collectionId, limit: PAGE_LIMIT });
console.log(JSON.stringify({ count: (page.features ?? []).length }));
