window.HistoryView = {
  props: ["events"],
  template: `
  <div class="panel">
    <h3>业务时间线</h3>
    <table>
      <thead><tr><th>类型</th><th>编码</th><th>状态</th><th>费率符号核对</th><th>时间</th></tr></thead>
      <tbody>
        <tr v-for="(r,i) in events" :key="i">
          <td>{{ r.kind }}</td><td>{{ r.code }}</td><td>{{ r.status }}</td>
          <td>
            <template v-if="r.kind==='funding'">
              <span v-if="r.funding_sign_ok === true" class="tag ok">符号一致</span>
              <span v-else-if="r.funding_sign_ok === false" class="tag warn">费率符号异常告警：反号 {{ r.funding_inverted_rows }} 行</span>
              <span v-else class="tag">未计提</span>
            </template>
            <span v-else>—</span>
          </td>
          <td>{{ r.created_at }}</td>
        </tr>
      </tbody>
    </table>
  </div>`
};
