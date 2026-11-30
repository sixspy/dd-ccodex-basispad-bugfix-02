window.SleevesView = {
  props: ["rows"],
  emits: ["refresh"],
  template: `
  <div class="panel">
    <h3>策略纸面簿</h3>
    <p class="err" v-if="rows.some(r => r.funding_sign_ok === false)">
      费率符号异常告警：存在多头正费率却记正支付的反号计提，策略簿已实现盈亏方向被推反，须整笔回滚校正（费率符号埋雷案）。
    </p>
    <table>
      <thead><tr><th>编码</th><th>名称</th><th>负责人</th><th>权益</th><th>敞口上限</th><th>费率已实现</th><th>权益差额</th><th>符号核对</th><th>状态</th></tr></thead>
      <tbody>
        <tr v-for="r in rows" :key="r.id">
          <td>{{ r.code }}</td><td>{{ r.title }}</td><td>{{ r.owner }}</td>
          <td>{{ r.base_equity }}</td><td>{{ r.max_gross_exposure }}</td>
          <td>{{ r.funding_payment_total }}</td>
          <td>{{ r.funding_equity_drift }}<small v-if="r.funding_equity_drift !== 0">（推偏）</small></td>
          <td>
            <span v-if="r.funding_sign_ok" class="tag ok">符号一致</span>
            <span v-else class="tag warn">费率符号异常：反号</span>
          </td>
          <td><span class="tag" :class="r.status==='active'?'ok':(r.status==='frozen'?'warn':'')">{{ r.status }}</span></td>
        </tr>
      </tbody>
    </table>
  </div>`
};
