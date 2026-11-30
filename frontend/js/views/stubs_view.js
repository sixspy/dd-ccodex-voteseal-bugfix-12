window.VSStubs = {
  data() { return { rows: [], health: null, reconcile: null, err: "", msg: "" }; },
  async mounted(){ await this.load(); },
  methods: {
    async load(){
      try {
        this.rows = await VSApi.stubs();
        this.health = await VSApi.bridgeHealth();
        this.reconcile = await VSApi.stubShadowReconcile();
        this.err = "";
      } catch(e){ this.err = e.message; }
    },
    async hit(name){
      try {
        if (name==='l1_rpc') await VSApi.stubL1();
        else await VSApi.stubOracle();
        this.msg = "意外成功";
      } catch(e){
        // 501 是预期失败：显式标红并刷新对账，不允许呈现成成功态
        this.err = "试调失败（预期 501）：" + e.message;
        this.msg = "";
      }
      await this.load();
    }
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="msg ok" v-if="msg">{{ msg }}</div>
    <div class="panel" v-if="health">
      <h2>桥接健康（失败证据）</h2>
      <div class="msg" :class="health.l1_ready ? 'ok' : 'err'">
        l1_rpc={{ health.l1_rpc_status }}，HTTP {{ health.l1_http }}
      </div>
      <div class="msg err" v-if="!health.l1_ready">{{ health.fail_evidence }}</div>
      <div class="msg">正式回执 {{ health.official_receipts }} 笔 · 空桩阻断影子回执 {{ health.shadow_blocked_receipts }} 笔</div>
    </div>
    <div class="panel" v-if="reconcile">
      <h2>影子回执跨表对账</h2>
      <div class="msg" :class="reconcile.all_matched ? 'ok' : 'err'">
        影子 {{ reconcile.shadow_total }} 笔，配对审计 {{ reconcile.matched_total }} 笔，
        账实{{ reconcile.all_matched ? "相符" : "不符" }}
      </div>
    </div>
    <div class="panel">
      <h2>外部空桩</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>名称</th><th>标题</th><th>状态</th><th>失败证据</th><th>说明</th><th></th></tr></thead>
          <tbody>
            <tr v-for="r in rows" :key="r.name">
              <td>{{ r.name }}</td><td>{{ r.title }}</td>
              <td><span class="tag" :class="r.status==='ready' ? 'ok' : 'bad'">{{ r.status }}</span></td>
              <td class="msg err">{{ r.fail_evidence || '—' }}</td>
              <td>{{ r.note }}</td>
              <td><button class="btn ghost" @click="hit(r.name)">试调（期望 501）</button></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>`
};
