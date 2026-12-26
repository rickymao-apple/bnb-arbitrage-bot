// Run the actual dashboard JS against an in-memory page and simulated HTTP responses.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const html = readFileSync(__dirname + '/../frontend/templates/index.html', 'utf8');

function setup() {
    const fields = Object.fromEntries(Array.from(html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g),
        m => [m[1], {checked: / checked/.test(m[0]), value: '', innerHTML: '', textContent: ''}]));
    const status = {session_id:'s1', testnet:false, engine_running:true, api_configured:false};
    const rows = [{symbol:'AAAUSDT', spot_price:0.000012, futures_price:0.0000123, funding_rate:0.01,
        annualized_rate:10.95, premium:2.5, funding_interval_hours:8, next_funding_time:'2027-01-01T00:00:00Z'}];
    const snapshot = {data:rows, last_scan:'2026-12-25T12:00:00Z', skipped_rows:1, min_rate:0.04};
    const calls = [], alerts = [];
    let tick;
    const ctx = vm.createContext({Headers, console, alert:s=>alerts.push(s), setInterval:fn=>{tick=fn;},
        document:{getElementById:id=>fields[id], visibilityState:'visible', addEventListener(){}},
        window:{fetch:async url=>{
            calls.push(url);
            const result = {'/api/status':{data:status}, '/api/strategy':{data:{min_funding_rate:0.04}},
                '/api/opportunities/latest':{...snapshot,session_id:status.session_id,testnet:status.testnet}};
            return {json:async()=>({success:true, ...result[url]})};
        }}
    });
    vm.runInContext(html.match(/<script>([\s\S]+?)<\/script>/)[1], ctx);
    fields.dashboardToken.value = 'test';
    return {ctx,fields,status,snapshot,calls,alerts,tick:async()=>{tick(); await new Promise(setImmediate);}};
}

test('polls the cached snapshot, resyncs running state and displays tiny quotes',async()=>{
    const {ctx,fields,calls,tick,snapshot} = setup();
    await ctx.unlockDashboard();
    assert.equal(fields.statEngine.textContent,'运行中');
    assert.equal(fields.useTestnet.checked,false);
    assert.equal(fields.startBtn.disabled,true);
    assert.match(fields.opportunitiesBody.innerHTML,/0\.0000123/);
    assert.equal(fields.statSkipped.textContent,1);
    snapshot.data[0].symbol = 'BBBUSDT';
    for(let n=0;n<3;n++) await tick();
    assert.match(fields.opportunitiesBody.innerHTML,/BBBUSDT/);
    assert.equal(calls.filter(u=>u==='/api/opportunities/latest').length,4);
    assert.equal(calls.filter(u=>u.includes('opportunities?')).length,0);
});

test('network change clears previous data, even after a reconnect',async()=>{
    const {ctx,fields,status,snapshot,tick} = setup();
    await ctx.unlockDashboard();
    Object.assign(status,{session_id:'s2',testnet:true,engine_running:false});
    snapshot.last_scan = null;
    await tick();
    assert.equal(fields.useTestnet.checked,true);
    assert.equal(fields.statEngine.textContent,'已停止');
    assert.doesNotMatch(fields.opportunitiesBody.innerHTML,/AAAUSDT/);
});

test('blank manual filter follows saved strategy while zero remains valid',async()=>{
    const {ctx,fields,calls,alerts} = setup();
    await ctx.unlockDashboard();
    await ctx.scanOpportunities();
    assert.ok(calls.includes('/api/opportunities?min_rate=0.04&limit=30'));
    fields.minRateFilter.value = '0';
    await ctx.scanOpportunities();
    assert.ok(calls.includes('/api/opportunities?min_rate=0&limit=30'));
    assert.deepEqual(alerts, []);
});
