/* 注册审核列表面板：独立审核页与邀请码卡片抽屉共用同一套加载 / 审核逻辑 */
window.RegistrationReviewsPanel = {
  delimiters: ['[[', ']]'],
  template: [
    '<div class="review-panel">',
    '  <div class="review-toolbar">',
    '    <el-radio-group v-model="reviewStatus" @change="onFilterChange">',
    '      <el-radio-button value="pending">待审核<span class="review-badge">[[ statusCounts.pending ]]</span></el-radio-button>',
    '      <el-radio-button value="approved">已通过<span class="review-badge review-badge-pass">[[ statusCounts.approved ]]</span></el-radio-button>',
    '      <el-radio-button value="rejected">已拒绝<span class="review-badge review-badge-reject">[[ statusCounts.rejected ]]</span></el-radio-button>',
    '    </el-radio-group>',
    '    <el-input v-model="search" placeholder="用户名 / 邀请码短码" clearable style="width: 200px"',
    '      @input="onSearchInput"></el-input>',
    '    <el-tag v-if="showFilterTag && activeInviteCodeId" closable type="warning" @close="onClearInviteFilter">',
    '      仅看邀请码：[[ activeInviteRemark || activeInviteCodeId ]]',
    '    </el-tag>',
    '    <span class="muted">审核通过后才正式创建账号</span>',
    '    <div style="flex: 1"></div>',
    '    <el-button size="default" @click="loadList">刷新</el-button>',
    '  </div>',
    '  <el-table v-loading="loading" :data="items" row-key="id" size="default" :empty-text="emptyText">',
    '    <el-table-column label="用户名" min-width="150">',
    '      <template #default="{ row }">',
    '        <el-tag :type="row.user_type === \'internal\' ? \'primary\' : \'success\'" size="default" style="margin-right: 4px">',
    '          [[ row.user_type === \'internal\' ? \'内部\' : \'外部\' ]]',
    '        </el-tag>[[ row.username ]]',
    '      </template>',
    '    </el-table-column>',
    '    <el-table-column label="手机号 / 邮箱" min-width="160">',
    '      <template #default="{ row }">[[ row.phone || row.email || \'-\' ]]</template>',
    '    </el-table-column>',
    '    <el-table-column label="其它资料" min-width="180" show-overflow-tooltip>',
    '      <template #default="{ row }">[[ extraText(row) ]]</template>',
    '    </el-table-column>',
    '    <el-table-column label="邀请码" min-width="150">',
    '      <template #default="{ row }">',
    '        <div class="code-text">[[ row.invite_short_code || \'-\' ]]</div>',
    '        <div class="muted">[[ row.invite_remark || \'-\' ]]</div>',
    '      </template>',
    '    </el-table-column>',
    '    <el-table-column label="提交时间" width="160">',
    '      <template #default="{ row }">[[ fmtTime(row.created_at) ]]</template>',
    '    </el-table-column>',
    '    <el-table-column label="状态" width="90" align="center">',
    '      <template #default="{ row }">',
    '        <el-tag :type="statusType(row.status)" size="default">[[ statusLabel(row.status) ]]</el-tag>',
    '      </template>',
    '    </el-table-column>',
    '    <el-table-column label="审核信息" min-width="170">',
    '      <template #default="{ row }">',
    '        <div v-if="row.status === \'pending\'" class="muted">等待审核</div>',
    '        <div v-else>[[ row.reviewed_by || \'-\' ]] · [[ fmtTime(row.reviewed_at) ]]</div>',
    '        <div v-if="row.review_note" class="muted">备注：[[ row.review_note ]]</div>',
    '      </template>',
    '    </el-table-column>',
    '    <el-table-column label="操作" width="200" align="center" fixed="right">',
    '      <template #default="{ row }">',
    '        <div class="review-ops">',
    '          <el-button-group v-if="row.status === \'pending\'" size="small">',
    '            <el-button type="primary" @click="onApprove(row)">通过</el-button>',
    '            <el-button type="danger" @click="onReject(row)">拒绝</el-button>',
    '          </el-button-group>',
    '          <el-button size="small" link type="primary" @click="openDetail(row)">查看内容</el-button>',
    '        </div>',
    '      </template>',
    '    </el-table-column>',
    '  </el-table>',
    '  <div class="pager-row" v-if="total > 0">',
    '    <el-pagination v-model:current-page="page" v-model:page-size="pageSize" :total="total"',
    '      :page-sizes="[10, 20, 50]" layout="total, sizes, prev, pager, next"',
    '      @current-change="loadList" @size-change="onSizeChange"></el-pagination>',
    '  </div>',
    '  <el-dialog v-model="detailVisible" title="注册填写内容" width="620px" append-to-body destroy-on-close>',
    '    <el-descriptions :column="1" border size="default">',
    '      <el-descriptions-item v-for="f in detailFields" :key="f.label" :label="f.label">',
    '        <span class="detail-value">[[ f.value ]]</span>',
    '      </el-descriptions-item>',
    '    </el-descriptions>',
    '    <template #footer>',
    '      <el-button @click="detailVisible = false">关闭</el-button>',
    '    </template>',
    '  </el-dialog>',
    '</div>'
  ].join(''),
  props: {
    // 指定邀请码时只查该码的申请（抽屉入口）
    inviteCodeId: { type: [Number, String], default: null },
    inviteRemark: { type: String, default: '' },
    // 独立页从 URL 读取 invite_code/remark 并展示可关闭的筛选标签
    showFilterTag: { type: Boolean, default: false }
  },
  data: function () {
    return {
      reviewStatus: 'pending',
      loading: false,
      items: [],
      total: 0,
      statusCounts: { pending: 0, approved: 0, rejected: 0 },
      page: 1,
      pageSize: 20,
      search: '',
      activeInviteCodeId: null,
      activeInviteRemark: '',
      searchTimer: null,
      // 填写内容弹窗
      detailVisible: false,
      detailRow: null,
      // 字段元数据（key → {label, type, options}），用于把填写内容显示为中文
      fieldMeta: {}
    };
  },
  mounted: function () {
    this.activeInviteCodeId = this.inviteCodeId;
    this.activeInviteRemark = this.inviteRemark;
    if (this.showFilterTag) {
      var query = new URLSearchParams(location.search);
      if (query.get('invite_code')) {
        this.activeInviteCodeId = query.get('invite_code');
        this.activeInviteRemark = query.get('remark') || '';
      }
    }
    this.loadFieldMeta();
    this.loadList();
  },
  computed: {
    // 空态文案跟随当前状态 tab，抽屉里也不会只剩一片空白
    emptyText: function () {
      return '暂无' + this.statusLabel(this.reviewStatus) + '记录';
    },
    // 「查看内容」弹窗里的字段清单：审核基础信息 + 用户填写的全部字段
    detailFields: function () {
      var row = this.detailRow;
      if (!row) return [];
      var items = [
        { label: '用户名', value: row.username || '-' },
        { label: '用户类型', value: row.user_type_label || (row.user_type === 'internal' ? '内部用户' : '外部游客') },
        { label: '邀请码', value: (row.invite_short_code || '-') + (row.invite_remark ? '（' + row.invite_remark + '）' : '') },
        { label: '提交时间', value: this.fmtTime(row.created_at) },
        { label: '当前状态', value: this.statusLabel(row.status) }
      ];
      if (row.status !== 'pending') {
        items.push({ label: '审核人', value: row.reviewed_by || '-' });
        items.push({ label: '审核时间', value: this.fmtTime(row.reviewed_at) });
        items.push({ label: '审核备注', value: row.review_note || '-' });
      }
      var values = row.extra_values || {};
      var self = this;
      Object.keys(values).forEach(function (key) {
        items.push({ label: self.fieldLabel(key), value: self.fieldDisplay(key, values[key]) });
      });
      return items;
    }
  },
  methods: {
    fmtTime: AdminUI.fmtTime,
    statusLabel: function (status) {
      return { pending: '待审核', approved: '已通过', rejected: '已拒绝' }[status] || status;
    },
    statusType: function (status) {
      return { pending: 'warning', approved: 'success', rejected: 'danger' }[status] || 'info';
    },
    extraText: function (row) {
      var values = row.extra_values || {};
      var parts = [];
      Object.keys(values).forEach(function (key) {
        var value = values[key];
        if (value === null || value === undefined || value === '') return;
        parts.push(key + '：' + value);
      });
      return parts.length ? parts.join('；') : '-';
    },
    // 注册字段元数据：把填写内容的 key 显示为中文标签、下拉值显示为中文选项
    loadFieldMeta: function () {
      var self = this;
      WorkDesktop.request.get('/api/v1/admin/invite-fields').then(function (res) {
        if (res && res.success && res.data) {
          var meta = {};
          (res.data.items || []).forEach(function (item) {
            meta[item.key] = item;
          });
          self.fieldMeta = meta;
        }
      }).catch(function () {});
    },
    fieldLabel: function (key) {
      var meta = this.fieldMeta[key];
      return (meta && meta.label) || key;
    },
    fieldDisplay: function (key, value) {
      if (value === null || value === undefined || value === '') return '-';
      if (Array.isArray(value)) return value.length ? value.join('、') : '-';
      var meta = this.fieldMeta[key];
      if (meta && meta.type === 'select' && meta.options) {
        var matched = null;
        meta.options.forEach(function (option) {
          if (option.value === value) matched = option.label;
        });
        if (matched) return matched;
      }
      return String(value);
    },
    openDetail: function (row) {
      this.detailRow = row;
      this.detailVisible = true;
    },
    loadList: function () {
      var self = this;
      this.loading = true;
      var params = {
        status: this.reviewStatus,
        search: (this.search || '').trim(),
        page: this.page,
        page_size: this.pageSize
      };
      if (this.activeInviteCodeId) params.invite_code = this.activeInviteCodeId;
      WorkDesktop.request.get('/api/v1/admin/registration-applications', params).then(function (res) {
        if (res && res.success && res.data) {
          self.items = res.data.items || [];
          self.total = res.data.total || 0;
          self.statusCounts = res.data.status_counts || {
            pending: res.data.pending_count || 0, approved: 0, rejected: 0
          };
        } else {
          AdminUI.toastFail(res, '加载注册申请失败');
        }
      }).catch(function () {}).finally(function () {
        self.loading = false;
      });
    },
    onFilterChange: function () {
      this.page = 1;
      this.loadList();
    },
    onSizeChange: function () {
      this.page = 1;
      this.loadList();
    },
    onSearchInput: function () {
      var self = this;
      clearTimeout(this.searchTimer);
      this.searchTimer = setTimeout(function () {
        self.page = 1;
        self.loadList();
      }, 400);
    },
    onClearInviteFilter: function () {
      this.activeInviteCodeId = null;
      this.activeInviteRemark = '';
      this.page = 1;
      history.replaceState(null, '', location.pathname);
      this.loadList();
    },
    onApprove: function (row) {
      var self = this;
      ElementPlus.ElMessageBox.confirm(
        '确定通过「' + row.username + '」的注册申请吗？通过后将立即创建账号。',
        '通过注册申请',
        { type: 'warning', confirmButtonText: '通过', cancelButtonText: '取消' }
      ).then(function () {
        return WorkDesktop.request.request({
          url: '/api/v1/admin/registration-applications/' + row.id,
          method: 'patch',
          data: { status: 'approved' }
        });
      }).then(function (res) {
        if (res && res.success) {
          ElementPlus.ElMessage.success('已通过，账号已创建');
          self.loadList();
          self.$emit('changed');
        } else {
          AdminUI.toastFail(res, '审核失败');
        }
      }).catch(function () {});
    },
    onReject: function (row) {
      var self = this;
      ElementPlus.ElMessageBox.prompt(
        '请输入拒绝原因（选填）', '拒绝注册申请',
        { inputPlaceholder: '如：信息不完整', confirmButtonText: '拒绝', cancelButtonText: '取消' }
      ).then(function (result) {
        return WorkDesktop.request.request({
          url: '/api/v1/admin/registration-applications/' + row.id,
          method: 'patch',
          data: { status: 'rejected', review_note: (result && result.value) || '' }
        });
      }).then(function (res) {
        if (res && res.success) {
          ElementPlus.ElMessage.success('已拒绝');
          self.loadList();
          self.$emit('changed');
        } else {
          AdminUI.toastFail(res, '审核失败');
        }
      }).catch(function () {});
    }
  }
};
