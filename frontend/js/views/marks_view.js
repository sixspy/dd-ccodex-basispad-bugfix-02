window.MarksView = {
  props: ["rows", "mtm", "instruments"],
  emits: ["refresh"],
  data() {
    return { form: { instrument_id: "", mark: "", index_price: "" }, err: "" };
  },
  methods: {
    async save() {
      this.err = "";
      try {
        await BasisAPI.upsertMark({
          instrument_id: Number(this.form.instrument_id),
          mark: Number(this.form.mark),
          index_price: Number(this.form.index_price),
        });
        this.$emit("refresh");
      } catch (e) { this.err = e.message; }
    }
  },
  template: `
  <div>
    <div class="panel">
      <h3>更新标记价</h3>
      <div class="form-grid">
        <div><label>标的</label>
          <select v-model="form.instrument_id"><option value="">选择</option>
            <option v-for="i in instruments" :value="i.id">{{ i.symbol }}</option></select></div>
        <div><label>标记价</label><input v-model="form.mark" /></div>
        <div><label>指数价</label><input v-model="form.index_price" /></div>
      </div>
      <div class="row"><button class="btn" @click="save">写入</button></div>
      <div class="err" v-if="err">{{ err }}</div>
    </div>
    <div class="panel">
      <h3>标记价</h3>
      <table>
        <thead><tr><th>标的</th><th>标记</th><th>指数</th><th>基差(bps)</th><th>状态</th></tr></thead>
        <tbody>
          <tr v-for="r in rows" :key="r.instrument_id">
            <td>{{ r.symbol || r.instrument_id }}</td><td>{{ r.mark }}</td><td>{{ r.index_price }}</td>
            <td>{{ r.basis_bps }}</td><td>{{ r.status }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h3>盯市未实现</h3>
      <table>
        <thead><tr><th>簿</th><th>标的</th><th>仓位</th><th>均价</th><th>标记</th><th>UPNL</th><th>费率合计</th><th>符号核对</th><th>权益差额</th></tr></thead>
        <tbody>
          <tr v-for="(r,i) in mtm" :key="i">
            <td>{{ r.sleeve_id }}</td><td>{{ r.instrument_id }}</td><td>{{ r.qty }}</td>
            <td>{{ r.avg_entry }}</td><td>{{ r.mark }}</td><td>{{ r.upnl }}</td>
            <td>{{ r.funding_payment_total }}</td>
            <td>
              <span v-if="r.funding_sign_ok" class="tag ok">符号一致</span>
              <span v-else class="tag warn">费率符号异常告警：反号支付已污染正式计提</span>
            </td>
            <td>
              {{ r.funding_equity_drift }}
              <small v-if="r.funding_equity_drift !== 0">（权益被推偏，须校正）</small>
            </td>
          </tr>
        </tbody>
      </table>
      <p class="err" v-if="mtm.some(r => r.funding_sign_ok === false)">
        费率符号异常告警：存在多头正费率却记正支付的反号台账，盯市不得当作已正确计提（费率符号埋雷案）。
      </p>
    </div>
  </div>`
};
