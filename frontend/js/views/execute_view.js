window.VSExecute = {
  data() {
    return {
      rows: [], err: "", health: null,
      form: { code: "", queue_id: 1, note: "" }
    };
  },
  async mounted(){ await this.load(); },
  methods: {
    async load(){
      try {
        this.rows = await VSApi.receipts();
        this.health = await VSApi.bridgeHealth();
        this.err = "";
      } catch(e){ this.err = e.message; }
    },
    tagClass(status){ return status === "official" ? "ok" : "bad"; },
    isShadow(r){ return r.status === "shadow_blocked"; },
    async run(){
      try {
        await VSApi.execute(this.form);
        this.err = "";
      } catch(e){
        // 501 空桩失败属预期拒写，单独提示而非伪装成功
        this.err = e.message;
      }
      await this.load();
    }
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel" v-if="health">
      <h2>一层桥状态（空桩联查）</h2>
      <div class="msg" :class="health.l1_ready ? 'ok' : 'err'">
        l1_rpc：{{ health.l1_rpc_status }} · HTTP {{ health.l1_http }}
        <span v-if="!health.l1_ready"> — {{ health.fail_evidence }}</span>
      </div>
      <div class="msg err" v-if="!health.l1_ready">
        空桩未就绪：执行将返回 501，正式回执拒写，仅落影子回执（当前阻断 {{ health.shadow_blocked_receipts }} 笔，正式 {{ health.official_receipts }} 笔）
      </div>
    </div>
    <div class="panel">
      <h2>执行到期提案</h2>
      <div class="form-row">
        <div class="field"><label>回执号</label><input v-model="form.code" /></div>
        <div class="field"><label>时锁条目 ID（ready）</label><input type="number" v-model.number="form.queue_id" /></div>
      </div>
      <button class="btn" @click="run">写入执行回执（空桩失败将拒写正式回执）</button>
    </div>
    <div class="panel">
      <h2>执行回执</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>回执</th><th>提案</th><th>队列</th><th>状态</th><th>摘要</th><th>执行人</th></tr></thead>
          <tbody>
            <tr v-for="r in rows" :key="r.id">
              <td>{{ r.code }}</td><td>{{ r.proposal_id }}</td><td>{{ r.queue_id }}</td>
              <td><span class="tag" :class="tagClass(r.status)">{{ r.status }}</span></td>
              <td>{{ r.tx_digest }}<div class="msg err" v-if="isShadow(r)">空桩 501 阻断，非正式回执：{{ r.note }}</div></td>
              <td>{{ r.executed_by }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>`
};
