// SPDX-License-Identifier: GPL-3.0-or-later
// Adapted from ZZX-Cui/zzx-mijia-app-cli v0.1.5 src/scenes.js, catalogue().
// Use the installed client's normal session. Only resolve cards in the owner's
// selected household. The public model catalogue lacks actual action payloads.
const service = '/appgateway/miot/appsceneservice/AppSceneService/';

export function bindScenes(client, reference = '') {
  const request = client.cloud.request.bind(client.cloud);
  // A simple list can be stale right after Edit. Never accept "absent" from
  // one list alone. The stock client silently drops full-only definitions.
  client.scenes = async home => {
    const args = {app_version:20, get_type:2, home_id:String(home.id), owner_uid:String(home.uid)};
    const full = await request(service + 'GetSceneList', args);
    const simple = await request(service + 'GetSimpleSceneList', args);
    if (full?.has_more || simple?.has_more || !Array.isArray(full?.scene_info_list) ||
        !Array.isArray(simple?.auto_scene_info_list) || !Array.isArray(simple.manual_scene_info_list))
      throw Error('Partial scene inventory');
    const definitions = new Map(full.scene_info_list.map(x => [x.scene_id, x]));
    if (definitions.size !== full.scene_info_list.length) throw Error('Duplicate definitions');
    const rows = [];
    for (const [kind, list] of [['automation',simple.auto_scene_info_list],
                                ['manual',simple.manual_scene_info_list], ['voice',simple.voice_scene_info_list ?? []]]) {
      for (const row of list) {
        const definition = definitions.get(row.scene_id);
        if (!definition || typeof row.scene_id !== 'string' || !row.scene_id ||
            typeof definition.name !== 'string' || typeof row.name !== 'string' ||
            (kind === 'automation' && definition.name !== row.name) ||
            String(definition.home_id) !== args.home_id ||
            (row.enable != null && definition.enable !== row.enable))
          throw Error('Inconsistent scene inventory');
        definitions.delete(row.scene_id);
        rows.push({...row,kind,definition,fullDefinition:true});
      }
    }
    if (definitions.size) throw Error('Unlisted scene definitions');
    return rows;
  };

  // Preserve the client's receipts, preflight, single send and readback.
  // AppSceneService uses the same endpoint for updates. A new scene
  // carries no existing scene ID. Keep the zero sentinel in the receipt.
  client.cloud.request = async (path, body, options) => {
    if (path !== service + 'Edit' || !options?.write)
      return request(path,body,options);
    if (body?.scene_id !== '0') {
      // Switching only: after saveScene's fingerprint check, never resubmit
      // the full definition. handle() verifies the state by independent readback.
      if (!/^[1-9]\d*$/.test(body?.scene_id ?? '') || typeof body?.enable !== 'boolean')
        throw Error('Expected an existing automation');
      const ack = await request(service + 'SetSceneStatus',
        {scene_id:body.scene_id,enable:body.enable},options);
      if (ack === false) throw Error('Switch not confirmed');
      return {scene_id:body.scene_id};
    }
    if (body.enable !== false || ![0,1].includes(body.type)) throw Error('Expected a disabled automation');
    const wire = {...body, scene_name:body.name, edit_from:0};
    delete wire.scene_id;
    if (wire.timewindow == null) delete wire.timewindow;
    try {
      const result = await request(path,wire,options);
      const key = result?.scene_id ?? result?.data?.scene_id ?? result?.us_id ?? result;
      if ((typeof key === 'string' || Number.isSafeInteger(key)) && /^[1-9]\d*$/.test(String(key))) {
        return {scene_id: String(key)};
      }
      return result;
    } catch (e) {
      if (e?.code === 'API' && e.details?.serverCode === -401300002) {
        e.createRejected = true;
        if (/^[a-f0-9]{8}$/.test(reference)) e.details.clientReference = reference;
      }
      throw e;
    }
  };
}

export function bindCatalog(client) {
  const lookup = new Map();
  const homes = client.homes.bind(client);
  client.homes = async () => {
    const list = await homes();
    lookup.clear();
    for (const home of list) lookup.set(String(home.id), String(home.uid));
    return list;
  };
  client.automationOptions = async item => {
    const owner = lookup.get(String(item.home_id));
    if (!owner || !item.did || !item.model) throw Error('Missing household binding');
    let cursor = {};
    const seen = new Set(), actions = new Map(), triggers = new Map();
    for (let page = 0; page < 12; page++) {
      const data = await client.cloud.request('/appgateway/miot/appsceneservice/AppSceneService/GetSceneTCAConfigV3', {
        app_version:13, query_type:1, with_spec:1, limit:20, status_filter:1,
        home_data_list:[{home_id:String(item.home_id), owner_uid:owner, did:[item.did]}], ...cursor
      });
      const groups = data?.TCA_list?.model_TCA_list;
      if (!Array.isArray(groups)) throw Error('Incomplete device catalogue');
      for (const group of groups) {
        if (group?.model !== item.model) continue;
        if (group.dids != null && !group.dids.some(d=>String(d?.did??d)===item.did)) continue;
        if (!group.value || !(Array.isArray(group.value.action_list) || Array.isArray(group.value.launch))) {
          throw Error('Unrecognized device catalogue');
        }
        for (const a of group.value.action_list ?? []) actions.set(JSON.stringify(a),a);
        for (const t of group.value.launch ?? []) triggers.set(JSON.stringify(t),t);
      }
      if (!data.has_more) return {model:item.model,actions:[...actions.values()],triggers:[...triggers.values()]};
      cursor = {max_home_id:data.max_home_id, max_did:data.max_did};
      const key = JSON.stringify(cursor);
      if (seen.has(key)) break;
      seen.add(key);
    }
    throw Error('Partial device catalogue');
  };
}
