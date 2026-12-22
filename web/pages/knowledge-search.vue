<template>
  <div class="kb-search-page">
    <!-- Page header -->
    <header class="page-header">
      <div class="header-content">
        <div class="header-left">
          <div class="header-icon">
            <SearchOutlined />
          </div>
          <div class="header-text">
            <h1 class="header-title">{{ $t('search.title') }}</h1>
            <p class="header-subtitle">{{ $t('search.subtitle') }}</p>
          </div>
        </div>
        <div class="header-actions">
          <a-button class="action-btn" @click="handleReindex" :loading="reindexing">
            <SyncOutlined />
            <span>{{ $t('search.rebuildIndex') }}</span>
          </a-button>
        </div>
      </div>
    </header>

    <main class="main-content">
      <!-- Search area -->
      <div class="search-card">
        <!-- Retrieval policy: GHR v2 only -->
        <div class="mode-bar">
          <div class="mode-label">{{ $t('search.strategy') }}:</div>
          <a-tag color="blue">{{ $t('search.ghr') }}</a-tag>
          <span class="muted">{{ $t('search.ghrHint') }}</span>
        </div>

        <!-- Search box -->
        <div class="search-row">
          <a-input-search
            v-model:value="searchQuery"
            :placeholder="$t('search.placeholder')"
            :enter-button="$t('search.searchBtn')"
            size="large"
            class="search-input"
            @search="handleSearch"
          />
        </div>

        <!-- Quick options -->
        <div class="options-bar">
          <div class="option-group">
            <span class="option-label">{{ $t('search.kbScope') }}:</span>
            <a-select
              v-model:value="selectedKbId"
              style="width: 220px;"
              size="small"
              :placeholder="$t('search.allKbs')"
              allow-clear
              :options="kbOptions"
            />
          </div>
          <div class="option-group">
            <a-tooltip :title="$t('search.ghrHint')">
              <span class="option-label">{{ $t('search.routePolicy') }}:</span>
            </a-tooltip>
            <span class="muted">GHR v2.4 · strict scope · content-first fusion · source-document budget · content gate</span>
          </div>
        </div>

        <!-- Advanced options (collapsible; empty values = server defaults) -->
        <a-collapse :bordered="false" class="advanced-collapse">
          <a-collapse-panel key="advanced" :header="$t('search.advancedOptions')">
            <div class="options-bar advanced-bar">
              <div class="option-group">
                <span class="option-label">{{ $t('search.topK') }}:</span>
                <a-input-number v-model:value="topK" :min="1" :max="50" size="small" style="width: 80px;" />
              </div>
              <div class="option-group">
                <span class="option-label">{{ $t('search.rerank') }}:</span>
                <a-switch v-model:checked="optRerank" size="small" @change="optRerankTouched = true" />
              </div>
              <div class="option-group">
                <span class="option-label">{{ $t('search.gateMode') }}:</span>
                <a-select
                  v-model:value="optGateMode"
                  size="small"
                  style="width: 130px;"
                  :placeholder="$t('search.followServer')"
                  allow-clear
                  :options="[
                    { value: 'fixed', label: $t('search.gateFixed') },
                    { value: 'adaptive', label: $t('search.gateAdaptive') },
                  ]"
                />
              </div>
              <div class="option-group">
                <span class="option-label">{{ $t('search.scopeDiscovery') }}:</span>
                <a-select
                  v-model:value="optScopeDiscovery"
                  size="small"
                  style="width: 130px;"
                  :placeholder="$t('search.followServer')"
                  allow-clear
                  :options="[
                    { value: 'auto', label: $t('search.discoveryAuto') },
                    { value: 'off', label: $t('search.discoveryOff') },
                  ]"
                />
              </div>
              <div class="option-group">
                <span class="option-label">{{ $t('search.discoveryTopK') }}:</span>
                <a-input-number v-model:value="optDiscoveryTopK" :min="1" :max="50" size="small" style="width: 90px;" :placeholder="$t('search.followServer')" />
              </div>
            </div>
          </a-collapse-panel>
        </a-collapse>

        <!-- Quick tag filter -->
        <div class="tag-bar" v-if="allTags.length > 0">
          <span class="tag-label">{{ $t('kb.tags') }}:</span>
          <div class="tag-list">
            <a-tag
              v-for="tag in allTags.slice(0, 15)"
              :key="tag"
              :class="['quick-tag', { active: selectedTag === tag }]"
              @click="toggleTagFilter(tag)"
            >{{ tag }}</a-tag>
          </div>
        </div>
      </div>

      <!-- Results area -->
      <a-spin :spinning="loading">
        <!-- Catalog view -->
        <div v-if="view === 'catalog'">
          <EmptyState
            v-if="catalog.length === 0 && !loading"
            :icon="DatabaseOutlined"
            :title="$t('kb.noKb')"
          />
          <div v-else class="kb-grid">
            <div
              v-for="kb in catalog"
              :key="kb.kbId"
              class="kb-card"
              @click="openKb(kb)"
            >
              <div class="kb-card-icon">
                <DatabaseOutlined />
              </div>
              <div class="kb-card-body">
                <div class="kb-card-name">{{ kb.name }}</div>
                <div class="kb-card-desc">{{ kb.description || $t('common.noDescription') }}</div>
                <div class="kb-card-stat">
                  <FileTextOutlined />
                  <span>{{ kb.documentCount }} {{ $t('kb.docs') }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- KB document list (with sub-KBs) -->
        <div v-else-if="view === 'kb-docs'">
          <!-- Breadcrumb navigation -->
          <div class="breadcrumb-bar">
            <a-button type="link" size="small" @click="goBackToCatalog">
              <DatabaseOutlined />
              <span>{{ $t('search.allKbs') }}</span>
            </a-button>
            <template v-for="(histKb, hi) in kbNavHistory" :key="histKb.kbId">
              <span class="breadcrumb-sep">/</span>
              <a-button type="link" size="small" @click="navigateToKb(histKb)">{{ histKb.name }}</a-button>
            </template>
            <span class="breadcrumb-sep">/</span>
            <span class="breadcrumb-current">{{ activeKb?.name }}</span>
          </div>

          <!-- Sub-KB cards -->
          <div v-if="subKbList.length > 0" class="sub-kb-section">
            <div class="section-title">
              <DatabaseOutlined />
              <span>{{ $t('search.subKbTitle', { n: subKbList.length }) }}</span>
            </div>
            <div class="sub-kb-grid">
              <div
                v-for="subKb in subKbList"
                :key="subKb.kbId"
                class="sub-kb-card"
                @click="openKb(subKb)"
              >
                <div class="sub-kb-card-icon">
                  <DatabaseOutlined />
                </div>
                <div class="sub-kb-card-body">
                  <div class="sub-kb-card-name">{{ subKb.name }}</div>
                  <div class="sub-kb-card-desc">{{ subKb.description || $t('common.noDescription') }}</div>
                  <div class="sub-kb-card-stat">
                    <FileTextOutlined />
                    <span>{{ $t('search.docCount', { n: subKb.documentCount }) }}</span>
                  </div>
                </div>
                <div class="sub-kb-card-arrow">
                  <RightOutlined />
                </div>
              </div>
            </div>
          </div>

          <!-- Document list -->
          <div v-if="kbDocuments.length > 0" class="doc-section">
            <div class="section-title">
              <FileTextOutlined />
              <span>{{ $t('search.docTitle', { n: kbDocuments.length }) }}</span>
            </div>
            <div class="doc-list">
              <div
                v-for="doc in kbDocuments"
                :key="doc.path"
                class="doc-item"
                @click="togglePreview(doc.path)"
              >
                <div class="doc-item-main">
                  <FileTextOutlined class="doc-icon" />
                  <div class="doc-info">
                    <div class="doc-name">{{ doc.name }}</div>
                    <div class="doc-desc">{{ doc.description || $t('common.noDescription') }}</div>
                  </div>
                </div>
                <div class="doc-item-side">
                  <a-tag v-if="doc.file_type" color="cyan">{{ doc.file_type }}</a-tag>
                  <div class="doc-tags-mini" v-if="doc.tags && doc.tags.length">
                    <a-tag v-for="t in doc.tags.slice(0, 3)" :key="t" color="green" size="small">{{ t }}</a-tag>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- Empty state -->
          <EmptyState
            v-if="subKbList.length === 0 && kbDocuments.length === 0 && !loading"
            :icon="FileTextOutlined"
            :title="$t('kb.noDocs')"
          />
        </div>

        <!-- Search results -->
        <div v-else-if="view === 'results'">
          <!-- Result stats + view switch -->
          <div class="results-summary" v-if="searchResults.length > 0">
            <div class="summary-left">
              <span class="summary-count">{{ $t('search.results') }}: {{ searchResults.length }}</span>
              <a-tag color="blue">{{ $t('search.ghr') }}</a-tag>
              <span class="summary-time" v-if="searchDuration > 0">{{ $t('search.duration', { n: searchDuration }) }}</span>
              <span class="summary-time" v-if="ghrMeta?.route">
                scope={{ ghrMeta.scope?.policy || ghrMeta.retrieval?.scope_policy || 'strict' }} · route={{ ghrMeta.route.confidence || 'low' }} · lanes={{ formatLanes(ghrMeta.retrieval?.lanes) }} · gate={{ ghrMeta.retrieval?.content_gate?.kept ?? '—' }}/{{ ghrMeta.retrieval?.content_gate?.candidates ?? '—' }} · fallback={{ ghrMeta.retrieval?.scope_fallback || 'none' }} · confidence={{ ghrMeta.confidence?.level || '—' }}
              </span>
            </div>
            <div class="summary-right">
              <div class="results-tab-switcher">
                <div :class="['tab-btn', { active: resultsTab === 'list' }]" @click="resultsTab = 'list'">
                  <UnorderedListOutlined /><span>{{ $t('search.listView') }}</span>
                </div>
                <div :class="['tab-btn', { active: resultsTab === 'graph' }]" @click="resultsTab = 'graph'">
                  <ShareAltOutlined /><span>{{ $t('search.graphView') }}</span>
                </div>
              </div>
              <a-switch v-model:checked="autoVerifyContent" :checked-children="$t('search.contentVerify')" :un-checked-children="$t('search.verifyOff')" size="small" />
            </div>
          </div>

          <!-- Tenant ACL denial (403 scope_forbidden) -->
          <a-alert
            v-if="scopeForbidden"
            type="error"
            show-icon
            :message="$t('search.scopeForbidden')"
            :description="scopeForbidden.detail || $t('search.scopeForbiddenHint')"
            style="margin-bottom: 12px;"
          />

          <!-- GHR upstream failure: unreachable / timeout / 5xx (RAG-02) -->
          <a-alert
            v-if="searchError"
            type="error"
            show-icon
            :message="$t('search.ghrUnavailable')"
            :description="searchError.message || $t('search.ghrUnavailableHint')"
            style="margin-bottom: 12px;"
          >
            <a-button
              v-if="searchError.retryable"
              size="small"
              type="primary"
              @click="handleSearch"
            >
              {{ $t('search.retry') }}
            </a-button>
          </a-alert>

          <a-alert
            v-if="ghrMeta?.abstain_recommended || ghrMeta?.retrieval?.content_gate?.low_confidence"
            type="warning"
            show-icon
            banner
            :message="$t('search.lowConfidence')"
            style="margin-bottom: 12px;"
          />

          <!-- Retrieval diagnostics (GHR v2.4 additive metadata) -->
          <a-collapse v-if="ghrMeta" :bordered="false" class="diag-collapse">
            <a-collapse-panel key="diag">
              <template #header>
                <span class="diag-panel-title">
                  <FieldTimeOutlined />
                  <span>{{ $t('search.diagnostics') }}</span>
                </span>
              </template>
              <template #extra>
                <a-button size="small" type="link" class="diag-export-btn" @click.stop="exportTrace">
                  <ExportOutlined />
                  <span>{{ $t('search.diagExportTrace') }}</span>
                </a-button>
              </template>

              <!-- (i) Scope & identity -->
              <div class="diag-section">
                <div class="diag-section-title"><SafetyOutlined /> {{ $t('search.diagScopeTitle') }}</div>
                <div class="diag-grid">
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagRequestedScope') }}</span>
                    <span class="diag-v">{{ diagRequestedScope }}</span>
                  </div>
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagResolvedScope') }}</span>
                    <span class="diag-v diag-mono">{{ diagResolvedScope }}</span>
                  </div>
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagScopePolicy') }}</span>
                    <span class="diag-v">{{ diagScopePolicy }}</span>
                  </div>
                  <div class="diag-item" v-if="diagAcl">
                    <span class="diag-k">{{ $t('search.diagAclEnforced') }}</span>
                    <span class="diag-v">
                      <a-tag :color="diagAcl.enforced ? 'green' : 'default'" size="small">{{ diagAcl.enforced ? $t('search.yes') : $t('search.no') }}</a-tag>
                    </span>
                  </div>
                  <div class="diag-item" v-if="diagAcl?.principal">
                    <span class="diag-k">{{ $t('search.diagPrincipal') }}</span>
                    <span class="diag-v">
                      {{ diagAcl.principal.username || diagAcl.principal.id || '—' }}
                      <a-tag v-if="diagAcl.principal.role" color="blue" size="small" style="margin-left: 6px;">{{ diagAcl.principal.role }}</a-tag>
                    </span>
                  </div>
                  <div class="diag-item" v-if="diagAcl">
                    <span class="diag-k">{{ $t('search.diagAllowedTenants') }}</span>
                    <span class="diag-v">{{ diagAllowedTenants }}</span>
                  </div>
                  <div class="diag-item" v-if="diagAcl?.scope_tenants?.length">
                    <span class="diag-k">{{ $t('search.diagScopeTenants') }}</span>
                    <span class="diag-v">{{ diagAcl.scope_tenants.join(', ') }}</span>
                  </div>
                  <div class="diag-item" v-if="diagAcl && diagAcl.allowed_kb_count !== undefined && diagAcl.allowed_kb_count !== null">
                    <span class="diag-k">{{ $t('search.diagAllowedKbCount') }}</span>
                    <span class="diag-v diag-mono">{{ diagAcl.allowed_kb_count }}</span>
                  </div>
                </div>
              </div>

              <!-- (ii) Scope discovery candidates -->
              <div class="diag-section">
                <div class="diag-section-title"><CompassOutlined /> {{ $t('search.diagDiscoveryTitle') }}</div>
                <div v-if="!diagDiscovery || discoveryRows.length === 0" class="diag-muted">{{ $t('search.diagDiscoveryNone') }}</div>
                <template v-else>
                  <div class="diag-line">
                    <span class="diag-k">{{ $t('search.diagDiscoveryMode') }}</span>
                    <span class="diag-v">{{ diagDiscovery.mode || '—' }}</span>
                    <span class="diag-k" style="margin-left: 16px;">{{ $t('search.diagSearchedKb') }}</span>
                    <span class="diag-v diag-mono">{{ diagDiscovery.searched_kb_count ?? '—' }}</span>
                    <span class="diag-k" style="margin-left: 16px;">{{ $t('search.diagDiscoveryFallback') }}</span>
                    <span class="diag-v">{{ diagDiscovery.fallback || '—' }}</span>
                  </div>
                  <a-table
                    :data-source="discoveryRows"
                    :columns="discoveryColumns"
                    :row-key="discoveryRowKey"
                    size="small"
                    :pagination="false"
                    class="diag-table"
                  >
                    <template #bodyCell="{ column, record }">
                      <template v-if="column.key === 'name'">
                        <span class="diag-strong">{{ record.name || record.kb_id || '—' }}</span>
                      </template>
                      <template v-else-if="column.key === 'path'">
                        <span class="diag-mono">{{ record.path || '—' }}</span>
                      </template>
                      <template v-else-if="column.key === 'leaf'">
                        <a-tag :color="record.leaf ? 'green' : 'default'" size="small">{{ record.leaf ? $t('search.yes') : $t('search.no') }}</a-tag>
                      </template>
                      <template v-else-if="column.key === 'selected'">
                        <a-tag :color="record.selected ? 'blue' : 'default'" size="small">{{ record.selected ? $t('search.yes') : $t('search.no') }}</a-tag>
                      </template>
                      <template v-else-if="column.key === 'score'">
                        <span class="diag-mono">{{ fmtNum(record.score, 4) }}</span>
                      </template>
                      <template v-else-if="column.key === 'lexical'">
                        <span class="diag-mono">{{ fmtNum(record.lexical, 3) }}</span>
                      </template>
                      <template v-else-if="column.key === 'metadata'">
                        <span class="diag-mono">{{ fmtNum(record.metadata, 3) }}</span>
                      </template>
                      <template v-else-if="column.key === 'dense'">
                        <span class="diag-mono">{{ fmtNum(record.dense, 3) }}</span>
                      </template>
                    </template>
                  </a-table>
                </template>
              </div>

              <!-- (iii) Content gate -->
              <div class="diag-section">
                <div class="diag-section-title"><LockOutlined /> {{ $t('search.diagGateTitle') }}</div>
                <div class="diag-grid">
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagGateMode') }}</span>
                    <span class="diag-v">{{ diagGate?.mode || '—' }}</span>
                  </div>
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagGateFloor') }}</span>
                    <span class="diag-v diag-mono">{{ fmtNum(diagGateFloor, 4) }}</span>
                  </div>
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagGateTopSim') }}</span>
                    <span class="diag-v diag-mono">{{ fmtNum(diagTopSimilarity, 4) }}</span>
                  </div>
                  <div class="diag-item">
                    <span class="diag-k">{{ $t('search.diagGateKept') }}</span>
                    <span class="diag-v diag-mono">{{ diagGate?.kept ?? '—' }} / {{ diagGate?.candidates ?? '—' }}</span>
                  </div>
                </div>
                <div class="diag-line" v-if="diagPool" style="margin-top: 6px;">
                  <span class="diag-k">{{ $t('search.diagPool') }}</span>
                  <span class="diag-v diag-mono">{{ diagPoolText }}</span>
                </div>
                <div class="diag-line" v-if="diagGateAdaptive">
                  <span class="diag-k">{{ $t('search.diagAdaptive') }}</span>
                  <span class="diag-v diag-mono">{{ diagAdaptiveText }}</span>
                </div>
                <div class="diag-dropped" v-if="droppedItems.length > 0">
                  <div class="diag-dropped-title">{{ $t('search.diagDropped') }} ({{ droppedItems.length }})</div>
                  <div class="diag-dropped-row" v-for="(d, di) in droppedItems" :key="`drop-${di}`">
                    <span class="diag-strong">{{ d.doc_name || d.doc_path || '—' }}</span>
                    <span class="diag-muted">{{ $t('search.chunk') }} {{ d.chunk_index ?? '—' }}</span>
                    <span class="diag-mono">{{ fmtNum(d.score, 4) }}</span>
                  </div>
                </div>
                <div class="diag-muted" v-else>{{ $t('search.diagDroppedNone') }}</div>
              </div>

              <!-- (iv) Timing breakdown -->
              <div class="diag-section">
                <div class="diag-section-title"><FieldTimeOutlined /> {{ $t('search.diagTimingTitle') }}</div>
                <div v-if="timingBars.length === 0" class="diag-muted">—</div>
                <template v-else>
                  <div class="diag-timing-row" v-for="bar in timingBars" :key="bar.key">
                    <span class="diag-timing-label">{{ bar.label }}</span>
                    <div class="diag-timing-track">
                      <div class="diag-timing-fill" :style="{ width: bar.pct + '%' }"></div>
                    </div>
                    <span class="diag-timing-ms diag-mono">{{ bar.ms }}ms</span>
                  </div>
                  <div class="diag-line" style="margin-top: 8px;">
                    <span class="diag-k">{{ $t('search.diagTimingTotal') }}</span>
                    <span class="diag-v diag-mono">{{ diagTiming?.total_ms ?? '—' }}ms</span>
                    <span class="diag-k" style="margin-left: 16px;">{{ $t('search.diagCatalogCacheHit') }}</span>
                    <span class="diag-v">{{ diagTiming?.catalog_cache_hit ? $t('search.yes') : $t('search.no') }}</span>
                    <span class="diag-k" style="margin-left: 16px;">{{ $t('search.diagDocCacheHits') }}</span>
                    <span class="diag-v diag-mono">{{ diagTiming?.doc_cache_hits ?? '—' }}</span>
                    <span class="diag-k" style="margin-left: 16px;">{{ $t('search.diagDocFetches') }}</span>
                    <span class="diag-v diag-mono">{{ diagTiming?.doc_fetches ?? '—' }}</span>
                  </div>
                </template>
              </div>

              <!-- (v) Rerank / answerability summary -->
              <div class="diag-section" v-if="diagRerank || diagAnswerability">
                <div class="diag-line" v-if="diagRerank">
                  <span class="diag-k">{{ $t('search.diagRerankTitle') }}</span>
                  <span class="diag-v">{{ diagRerankText }}</span>
                </div>
                <div class="diag-line" v-if="diagAnswerability">
                  <span class="diag-k">{{ $t('search.diagAnswerabilityTitle') }}</span>
                  <span class="diag-v">{{ diagAnswerabilityText }}</span>
                </div>
              </div>
            </a-collapse-panel>
          </a-collapse>

          <EmptyState
            v-if="searchResults.length === 0 && !loading && !scopeForbidden && !searchError"
            :icon="SearchOutlined"
            :title="$t('search.noResults')"
          />

          <!-- List view -->
          <div v-show="resultsTab === 'list'" class="results-list">
            <div
              v-for="(hit, index) in searchResults"
              :key="hit.path || hit.doc_id"
              class="result-card"
            >
              <div class="result-rank">#{{ index + 1 }}</div>
              <div class="result-body">
                <div class="result-header" @click="togglePreview(hit.path)">
                  <FileTextOutlined class="result-icon" />
                  <div class="result-info">
                    <div class="result-name">{{ hit.docName || hit.doc_name }}</div>
                    <div class="result-desc">{{ hit.description || $t('common.noDescription') }}</div>
                  </div>
                </div>

                <!-- Content preview snippet -->
                <div v-if="hit.content_preview" class="result-preview">
                  {{ hit.content_preview }}
                </div>

                <!-- GHR v2 evidence scores -->
                <div class="result-scores">
                  <div class="score-group" v-if="hit.score !== undefined">
                    <span class="score-label">{{ $t('search.ghrScore') }}</span>
                    <a-progress :percent="Math.round(Math.min(hit.score, 1) * 100)" :stroke-color="getScoreColor(hit.score)" size="small" style="width: 100px;" />
                    <span class="score-value">{{ hit.score.toFixed(4) }}</span>
                  </div>
                  <div class="score-group" v-if="hit.rrf !== undefined">
                    <span class="score-label">RRF</span>
                    <span class="score-value">{{ hit.rrf.toFixed(6) }}</span>
                  </div>
                  <div class="score-group" v-if="hit.sources?.length">
                    <span class="score-label">{{ $t('search.lanes') }}</span>
                    <a-tag v-for="s in hit.sources" :key="s" color="cyan" size="small">{{ s }}</a-tag>
                  </div>
                  <div class="score-group" v-if="hit.chunk_index !== undefined">
                    <span class="score-label">{{ $t('search.chunk') }}</span>
                    <span class="score-value">{{ hit.chunk_index }}</span>
                  </div>
                  <div class="score-group" v-if="hit.route_prior !== undefined && hit.route_prior !== null">
                    <span class="score-label">{{ $t('search.routePrior') }}</span>
                    <span class="score-value">{{ Number(hit.route_prior).toFixed(4) }}</span>
                  </div>
                  <div class="score-group" v-if="hit.answerability !== undefined && hit.answerability !== null">
                    <span class="score-label">{{ $t('search.answerability') }}</span>
                    <span class="score-value">{{ (Number(hit.answerability) * 100).toFixed(0) }}%</span>
                  </div>
                  <div class="score-group" v-if="hit.answer_type_match === true">
                    <a-tag color="green" size="small">{{ $t('search.answerTypeMatch') }}</a-tag>
                  </div>
                  <div class="score-group" v-else-if="hit.answer_type_match === false">
                    <a-tag color="orange" size="small">{{ $t('search.answerTypeMismatch') }}</a-tag>
                  </div>
                  <div class="score-group" v-if="hit.rerank_score !== undefined && hit.rerank_score !== null">
                    <span class="score-label">{{ $t('search.rerankScore') }}</span>
                    <span class="score-value">{{ Number(hit.rerank_score).toFixed(4) }}</span>
                  </div>
                </div>

                <!-- Metadata -->
                <div class="result-meta">
                  <a-tooltip :title="hit.kb_path || hit.kbName || hit.kb_name">
                    <a-tag color="purple">{{ hit.kbName || hit.kb_name }}</a-tag>
                  </a-tooltip>
                  <a-tag v-for="t in (hit.tags || []).slice(0, 4)" :key="t" color="green" size="small">{{ t }}</a-tag>
                  <span v-if="hit.path" class="result-path" :title="hit.path">{{ hit.path }}</span>
                </div>

                <!-- Content verification status -->
                <div v-if="autoVerifyContent && verificationMap[hit.path || hit.doc_id]" class="verify-status">
                  <CheckCircleOutlined v-if="verificationMap[hit.path || hit.doc_id]?.relevant" class="verify-pass" />
                  <WarningOutlined v-else class="verify-warn" />
                  <span>{{ verificationMap[hit.path || hit.doc_id]?.reason }}</span>
                </div>

                <!-- Graph relation button -->
                <div class="result-actions" v-if="hit.path">
                  <a-button size="small" type="link" @click="viewDocInGraph(hit.path)">
                    <ShareAltOutlined />
                    <span>{{ $t('search.viewRelationGraph') }}</span>
                  </a-button>
                </div>
              </div>
            </div>
          </div>

          <!-- Relation graph view -->
          <div v-show="resultsTab === 'graph'" class="search-graph-view">
            <div class="search-graph-layout">
              <div class="search-graph-canvas" ref="searchGraphContainerRef">
                <div class="graph-toolbar">
                  <a-tooltip :title="$t('graph.zoomIn')"><a-button type="text" size="small" class="tool-btn" @click="searchGraphZoom = Math.min(3, searchGraphZoom * 1.2)"><ZoomInOutlined /></a-button></a-tooltip>
                  <a-tooltip :title="$t('graph.zoomOut')"><a-button type="text" size="small" class="tool-btn" @click="searchGraphZoom = Math.max(0.2, searchGraphZoom * 0.8)"><ZoomOutOutlined /></a-button></a-tooltip>
                  <a-tooltip :title="$t('graph.resetView')"><a-button type="text" size="small" class="tool-btn" @click="searchGraphZoom = 1; searchGraphPanX = 0; searchGraphPanY = 0"><CompressOutlined /></a-button></a-tooltip>
                </div>
                <div class="graph-legend">
                  <div class="legend-item"><span class="legend-dot kb-dot"></span><span>{{ $t('search.kbLabel') }}</span></div>
                  <div class="legend-item"><span class="legend-dot doc-dot"></span><span>{{ $t('search.docLabel') }}</span></div>
                  <div class="legend-item"><span class="legend-dot tag-dot"></span><span>{{ $t('search.tagLabel') }}</span></div>
                </div>
                <svg :width="searchGraphWidth" :height="searchGraphHeight" @mousedown="onSearchGraphMouseDown" @mousemove="onSearchGraphMouseMove" @mouseup="onSearchGraphMouseUp" @mouseleave="onSearchGraphMouseUp" @wheel.prevent="onSearchGraphWheel" style="cursor: grab;">
                  <defs>
                    <radialGradient id="sgKbGrad"><stop offset="0%" stop-color="#4f7cff" /><stop offset="100%" stop-color="#2563eb" /></radialGradient>
                    <radialGradient id="sgDocGrad"><stop offset="0%" stop-color="#22d3ee" /><stop offset="100%" stop-color="#06b6d4" /></radialGradient>
                    <radialGradient id="sgTagGrad"><stop offset="0%" stop-color="#34d399" /><stop offset="100%" stop-color="#10b981" /></radialGradient>
                    <filter id="sgGlow"><feGaussianBlur stdDeviation="3" result="b" /><feMerge><feMergeNode in="b" /><feMergeNode in="SourceGraphic" /></feMerge></filter>
                  </defs>
                  <g :transform="`translate(${searchGraphPanX},${searchGraphPanY}) scale(${searchGraphZoom})`">
                    <line v-for="(edge, i) in searchGraphRenderedEdges" :key="`sge-${i}`" :x1="edge.x1" :y1="edge.y1" :x2="edge.x2" :y2="edge.y2" :stroke="edge.type === 'shared_tag' ? '#f59e0b' : edge.type === 'belongs_to' ? '#2563eb' : '#10b981'" :stroke-width="isSearchEdgeHighlighted(edge) ? 2.5 : 1" :stroke-opacity="isSearchEdgeHighlighted(edge) ? 0.8 : 0.25" :stroke-dasharray="edge.type === 'shared_tag' ? '4,3' : 'none'" />
                    <g v-for="node in searchGraphNodes" :key="node.id" :transform="`translate(${node.x},${node.y})`" style="cursor: pointer;" @click.stop="searchGraphNodeSelected = node" @mouseenter="searchGraphNodeHovered = node" @mouseleave="searchGraphNodeHovered = null">
                      <circle v-if="searchGraphNodeSelected?.id === node.id" :r="getGraphNodeRadius(node) + 8" fill="none" stroke="#2563eb" stroke-width="2" stroke-opacity="0.4" class="select-ring" />
                      <circle :r="getGraphNodeRadius(node)" :fill="getGraphNodeFill(node)" :stroke="'#fff'" :stroke-width="2" :filter="searchGraphNodeSelected?.id === node.id ? 'url(#sgGlow)' : ''" />
                      <text :y="getGraphNodeRadius(node) + 14" text-anchor="middle" :font-size="node.type === 'kb' ? '12px' : '10px'" :font-weight="node.type === 'kb' ? '700' : '500'" fill="var(--kb-fg)" style="pointer-events: none; user-select: none;">{{ node.label.length > (node.type === 'kb' ? 16 : 12) ? node.label.slice(0, node.type === 'kb' ? 16 : 12) + '…' : node.label }}</text>
                    </g>
                  </g>
                </svg>
                <div v-if="searchGraphNodes.length === 0" class="graph-empty">
                  <ShareAltOutlined style="font-size: 32px; color: var(--kb-fg-mute);" />
                  <p style="margin-top: 12px; color: var(--kb-fg-3);">{{ $t('search.searchFirst') }}</p>
                </div>
              </div>
              <!-- Graph node detail -->
              <aside class="search-graph-detail" v-if="searchGraphNodeSelected">
                <div class="sgd-header">
                  <div class="sgd-icon" :class="`icon-${searchGraphNodeSelected.type}`">
                    <DatabaseOutlined v-if="searchGraphNodeSelected.type === 'kb'" />
                    <FileTextOutlined v-else-if="searchGraphNodeSelected.type === 'document'" />
                    <TagOutlined v-else />
                  </div>
                  <div>
                    <h3 class="sgd-name">{{ searchGraphNodeSelected.label }}</h3>
                    <a-tag size="small" :class="`type-tag type-${searchGraphNodeSelected.type}`">{{ searchGraphNodeSelected.type === 'kb' ? $t('search.typeKb') : searchGraphNodeSelected.type === 'document' ? $t('search.typeDoc') : $t('search.typeTag') }}</a-tag>
                  </div>
                </div>
                <div v-if="searchGraphNodeSelected.description" class="sgd-desc">{{ searchGraphNodeSelected.description }}</div>
                <div v-if="searchGraphNodeSelected.kb_name" class="sgd-meta"><span class="meta-label">{{ $t('search.metaKb') }}</span><span>{{ searchGraphNodeSelected.kb_name }}</span></div>
                <div v-if="searchGraphNodeSelected.path" class="sgd-meta"><span class="meta-label">{{ $t('search.path') }}</span><span class="mono-path">{{ searchGraphNodeSelected.path }}</span></div>
                <div v-if="searchGraphNodeSelected.score !== undefined" class="sgd-meta"><span class="meta-label">{{ $t('search.score') }}</span><span>{{ searchGraphNodeSelected.score.toFixed(4) }}</span></div>
                <div v-if="searchGraphNodeSelected.tags && searchGraphNodeSelected.tags.length" class="sgd-meta">
                  <span class="meta-label">{{ $t('search.tagLabel') }}</span>
                  <div class="sgd-tags"><a-tag v-for="t in searchGraphNodeSelected.tags" :key="t" color="green" size="small">{{ t }}</a-tag></div>
                </div>
                <div class="sgd-related" v-if="searchGraphRelatedNodes.length > 0">
                  <div class="sgd-related-title"><ShareAltOutlined /> Related Nodes ({{ searchGraphRelatedNodes.length }})</div>
                  <div class="sgd-related-list">
                    <div v-for="rn in searchGraphRelatedNodes" :key="rn.id" class="sgd-related-item" @click="searchGraphNodeSelected = rn">
                      <div class="sgd-related-icon" :class="`icon-${rn.type}`">
                        <DatabaseOutlined v-if="rn.type === 'kb'" />
                        <FileTextOutlined v-else-if="rn.type === 'document'" />
                        <TagOutlined v-else />
                      </div>
                      <span>{{ rn.label }}</span>
                    </div>
                  </div>
                </div>
              </aside>
              <aside class="search-graph-detail search-graph-empty" v-else>
                <ShareAltOutlined style="font-size: 32px; color: var(--kb-primary); background: var(--kb-primary-soft); width: 64px; height: 64px; border-radius: 20px; display: grid; place-items: center;" />
                <p style="font-size: 15px; color: var(--kb-fg-2); font-weight: 600; margin: 16px 0 4px;">Click a graph node to view details</p>
                <p style="font-size: 13px; color: var(--kb-fg-mute); margin: 0;">Document, KB, and tag relationships at a glance</p>
              </aside>
            </div>
          </div>
        </div>
      </a-spin>

      <!-- Tenants & ACL (admin only) -->
      <a-collapse v-if="isAdmin" :bordered="false" class="acl-collapse" @change="onAclExpand">
        <a-collapse-panel key="acl">
          <template #header>
            <span class="diag-panel-title">
              <TeamOutlined />
              <span>{{ $t('acl.title') }}</span>
            </span>
          </template>
          <template #extra>
            <a-tag color="gold">{{ $t('acl.adminOnly') }}</a-tag>
          </template>
          <a-spin :spinning="aclLoading">
            <p class="acl-desc">{{ $t('acl.description') }}</p>
            <a-alert v-if="aclError" type="error" show-icon :message="aclError" style="margin-bottom: 12px;" />
            <div class="acl-toolbar">
              <div class="option-group">
                <span class="option-label">{{ aclDraft.enabled ? $t('acl.enabled') : $t('acl.disabled') }}:</span>
                <a-switch v-model:checked="aclDraft.enabled" size="small" />
              </div>
              <a-button size="small" @click="loadAcl">
                <ReloadOutlined />
                <span>{{ $t('acl.reload') }}</span>
              </a-button>
              <a-button size="small" type="primary" :loading="aclSaving" @click="saveAcl">
                <SaveOutlined />
                <span>{{ $t('acl.save') }}</span>
              </a-button>
            </div>

            <!-- Tenants -->
            <div class="acl-section-title">{{ $t('acl.tenants') }}</div>
            <div v-if="aclDraft.tenants.length === 0" class="diag-muted">{{ $t('acl.noTenants') }}</div>
            <div v-for="(tn, ti) in aclDraft.tenants" :key="`acl-tn-${ti}`" class="acl-tenant-row">
              <a-input v-model:value="tn.key" :placeholder="$t('acl.tenantKey')" size="small" class="acl-input-key" />
              <a-input v-model:value="tn.label" :placeholder="$t('acl.tenantLabel')" size="small" class="acl-input-label" />
              <div class="acl-roots-wrap">
                <a-textarea v-model:value="tn.rootsText" :placeholder="$t('acl.tenantRoots')" :rows="2" size="small" />
                <div class="acl-resolved" v-if="aclResolvedText(tn.key)">
                  <span class="diag-k">{{ $t('acl.resolvedKbs') }}:</span>
                  <span class="diag-v">{{ aclResolvedText(tn.key) }}</span>
                </div>
              </div>
              <a-button size="small" danger @click="removeTenant(ti)">{{ $t('acl.removeTenant') }}</a-button>
            </div>
            <a-button size="small" type="dashed" style="margin-top: 8px;" @click="addTenant">
              <PlusOutlined />
              <span>{{ $t('acl.addTenant') }}</span>
            </a-button>

            <!-- Bindings -->
            <div class="acl-section-title" style="margin-top: 20px;">{{ $t('acl.bindings') }}</div>
            <div v-if="aclDraft.bindings.length === 0" class="diag-muted">{{ $t('acl.noBindings') }}</div>
            <div v-for="(b, bi) in aclDraft.bindings" :key="`acl-bd-${bi}`" class="acl-binding-row">
              <a-select
                v-model:value="b.kind"
                size="small"
                class="acl-input-kind"
                :options="[
                  { value: 'id', label: $t('acl.kindId') },
                  { value: 'username', label: $t('acl.kindUsername') },
                  { value: 'role', label: $t('acl.kindRole') },
                  { value: 'default', label: $t('acl.kindDefault') },
                ]"
              />
              <a-input v-model:value="b.value" :placeholder="$t('acl.bindingValue')" size="small" class="acl-input-key" :disabled="b.kind === 'default'" />
              <a-input v-model:value="b.tenantsText" :placeholder="$t('acl.bindingTenants')" size="small" class="acl-input-tenants" />
              <span class="acl-principal diag-mono">{{ bindingPrincipal(b) }}</span>
              <a-button size="small" danger @click="removeBinding(bi)">{{ $t('acl.removeBinding') }}</a-button>
            </div>
            <a-button size="small" type="dashed" style="margin-top: 8px;" @click="addBinding">
              <PlusOutlined />
              <span>{{ $t('acl.addBinding') }}</span>
            </a-button>
          </a-spin>
        </a-collapse-panel>
      </a-collapse>

      <!-- Document preview drawer -->
      <a-drawer
        v-model:open="previewOpen"
        :title="previewTitle"
        placement="right"
        width="680"
      >
        <a-spin :spinning="previewLoading">
          <!-- Markdown rendering for .md files -->
          <div v-if="isPreviewMarkdown" class="preview-content preview-content-md">
            <div class="markdown-body" v-html="renderedPreview"></div>
          </div>
          <!-- Plain text / code for other files -->
          <div v-else class="preview-content">
            <pre>{{ previewContent }}</pre>
          </div>
          <div v-if="previewTruncated" class="preview-more">
            <a-button :loading="previewLoading" @click="loadMorePreview">
              <DownOutlined />
              <span>{{ $t('kb.loadMore') }}</span>
            </a-button>
          </div>
        </a-spin>
      </a-drawer>
    </main>
  </div>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { ref, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { message } from 'ant-design-vue'
import {
  SearchOutlined, DatabaseOutlined, FileTextOutlined,
  ArrowLeftOutlined, DownOutlined, SyncOutlined,
  CheckCircleOutlined, WarningOutlined,
  ShareAltOutlined, UnorderedListOutlined, TagOutlined,
  ZoomInOutlined, ZoomOutOutlined, CompressOutlined,
  RightOutlined,
  FieldTimeOutlined, SafetyOutlined, CompassOutlined, LockOutlined,
  ExportOutlined, TeamOutlined, ReloadOutlined, SaveOutlined, PlusOutlined,
} from '@ant-design/icons-vue'
import { useKbDocuments } from '~/composables/useKbDocuments'
import { useKbAdvancedSearch } from '~/composables/useKbAdvancedSearch'
import { useKbGraph } from '~/composables/useKbGraph'
import type { GraphData, GraphNode } from '~/composables/useKbGraph'
import { useAuth } from '~/composables/useAuth'
import { renderMarkdown } from '~/utils/markdown'
import { useMarkdownRenderer } from '~/composables/useMarkdownRenderer'
import 'katex/dist/katex.min.css'
const { t } = useI18n()


type View = 'catalog' | 'kb-docs' | 'results'

const docManager = useKbDocuments()
const advancedSearch = useKbAdvancedSearch()
const graphComposable = useKbGraph()

const loading = ref(false)
const reindexing = ref(false)
const resultsTab = ref<'list' | 'graph'>('list')

// KB navigation breadcrumb history
const kbNavHistory = ref<any[]>([])

// Graph related
const searchGraphData = ref<GraphData>({ nodes: [], edges: [] })
const searchGraphNodes = ref<any[]>([])
const searchGraphZoom = ref(1)
const searchGraphPanX = ref(0)
const searchGraphPanY = ref(0)
const searchGraphPanning = ref(false)
const searchGraphPanStart = ref({ x: 0, y: 0, px: 0, py: 0 })
const searchGraphNodeSelected = ref<any | null>(null)
const searchGraphNodeHovered = ref<any | null>(null)
const searchGraphSvgRef = ref<SVGSVGElement | null>(null)
const searchGraphContainerRef = ref<HTMLDivElement | null>(null)
const searchGraphWidth = ref(800)
const searchGraphHeight = ref(500)
let searchGraphAnimId: number | null = null

const view = ref<View>('catalog')
const searchQuery = ref('')
const selectedKbId = ref<string | undefined>(undefined)
const topK = ref(12)  // GHR candidate_cap / top_k
const autoVerifyContent = ref(false)
const selectedTag = ref<string>('')
const searchDuration = ref(0)
const ghrMeta = ref<any>(null)

// ── GHR v2.4 advanced options (empty/unset values = server defaults) ──
const optRerank = ref(false)
const optRerankTouched = ref(false)
const optGateMode = ref<'fixed' | 'adaptive' | undefined>(undefined)
const optScopeDiscovery = ref<'auto' | 'off' | undefined>(undefined)
const optDiscoveryTopK = ref<number | undefined>(undefined)
const lastQuery = ref('')

// ── Tenant ACL denial (403 scope_forbidden) ──
const scopeForbidden = ref<{ detail: string; scope: any } | null>(null)

// ── GHR upstream failure (RAG-02): unreachable / timeout / 5xx ──
const searchError = ref<{ code: string; retryable: boolean; message: string } | null>(null)

// ── Retrieval diagnostics (derived from ghrMeta, all defensive) ──
const diagScope = computed<any>(() => ghrMeta.value?.scope || null)
const diagAcl = computed<any>(() => diagScope.value?.acl || null)
const diagDiscovery = computed<any>(() => diagScope.value?.discovery || null)
const diagGate = computed<any>(() => ghrMeta.value?.retrieval?.content_gate || null)
const diagTiming = computed<any>(() => ghrMeta.value?.retrieval?.timing || null)
const diagRerank = computed<any>(() => ghrMeta.value?.retrieval?.rerank || null)
const diagAnswerability = computed<any>(() => ghrMeta.value?.retrieval?.answerability || null)

const fmtNum = (v: any, digits = 4): string =>
  v === undefined || v === null || v === '' ? '—' : Number(v).toFixed(digits)

const diagRequestedScope = computed(() => {
  const s = diagScope.value
  const requested = s?.requested ?? s?.kb_scope ?? s?.kb_id ?? ghrMeta.value?.requested_scope
  return String(requested ?? '').trim() || t('search.allKbs')
})
const diagResolvedScope = computed(() => {
  const s = diagScope.value
  if (typeof s?.resolved === 'string' && s.resolved) return s.resolved
  const ids = Array.isArray(s?.kb_ids) ? s.kb_ids : (Array.isArray(s?.resolved_ids) ? s.resolved_ids : [])
  if (ids.length > 0) return ids.join(', ')
  const searched = ghrMeta.value?.trace?.searched?.kb_ids
  if (Array.isArray(searched) && searched.length > 0) return searched.join(', ')
  return '—'
})
const diagScopePolicy = computed(() =>
  diagScope.value?.policy || ghrMeta.value?.retrieval?.scope_policy || ghrMeta.value?.policy || '—')
const diagAllowedTenants = computed(() => {
  const list = diagAcl.value?.allowed_tenants
  if (!Array.isArray(list)) return '—'
  return list.length > 0 ? list.join(', ') : '—'
})

const discoveryRows = computed<any[]>(() =>
  Array.isArray(diagDiscovery.value?.kb_candidates) ? diagDiscovery.value.kb_candidates : [])
const discoveryColumns = computed(() => [
  { key: 'name', title: t('search.diagColName') },
  { key: 'path', title: t('search.path') },
  { key: 'doc_count', title: t('search.diagColDocs'), width: 80 },
  { key: 'leaf', title: t('search.diagColLeaf'), width: 70 },
  { key: 'score', title: t('search.score'), width: 90 },
  { key: 'lexical', title: t('search.diagColLexical'), width: 90 },
  { key: 'metadata', title: t('search.diagColMetadata'), width: 100 },
  { key: 'dense', title: t('search.diagColDense'), width: 90 },
  { key: 'selected', title: t('search.diagColSelected'), width: 90 },
])
const discoveryRowKey = (r: any): string => String(r?.kb_id || r?.name || r?.path || '')

const diagGateFloor = computed<number | null>(() => {
  const g = diagGate.value
  if (g?.floor !== undefined && g?.floor !== null) return Number(g.floor)
  if (g?.absolute_floor !== undefined && g?.absolute_floor !== null) return Number(g.absolute_floor)
  const c = ghrMeta.value?.confidence
  if (c?.threshold !== undefined && c?.threshold !== null) return Number(c.threshold)
  return null
})
const diagTopSimilarity = computed<number | null>(() => {
  const g = diagGate.value
  if (g?.top_similarity !== undefined && g?.top_similarity !== null) return Number(g.top_similarity)
  const c = ghrMeta.value?.confidence
  if (c?.top_similarity !== undefined && c?.top_similarity !== null) return Number(c.top_similarity)
  return null
})
const diagPool = computed<any>(() => diagGate.value?.pool || null)
const diagPoolText = computed(() => {
  const p = diagPool.value
  if (!p) return ''
  return `n=${p.n ?? '—'} · median=${fmtNum(p.median, 4)} · MAD=${fmtNum(p.mad, 4)} · Q25=${fmtNum(p.q25, 4)} · Q75=${fmtNum(p.q75, 4)} · min=${fmtNum(p.min, 4)} · max=${fmtNum(p.max, 4)}`
})
const diagGateAdaptive = computed<any>(() => diagGate.value?.adaptive || null)
const diagAdaptiveText = computed(() => {
  const a = diagGateAdaptive.value
  if (!a) return ''
  return `k=${a.k ?? '—'} · z_min=${a.z_min ?? '—'} · z_top=${fmtNum(a.z_top, 3)} · floor=${fmtNum(a.abs_floor, 4)} · clamp=[${fmtNum(a.clamp_low, 3)}, ${fmtNum(a.clamp_high, 3)}]`
})
const droppedItems = computed<any[]>(() =>
  Array.isArray(diagGate.value?.dropped_items) ? diagGate.value.dropped_items : [])

const timingBars = computed(() => {
  const timing = diagTiming.value
  if (!timing || typeof timing !== 'object') return []
  const entries: Array<{ key: string; label: string }> = [
    { key: 'catalog_ms', label: t('search.diagTimingCatalog') },
    { key: 'discovery_ms', label: t('search.diagTimingDiscovery') },
    { key: 'content_ms', label: t('search.diagTimingContent') },
    { key: 'docs_ms', label: t('search.diagTimingDocs') },
    { key: 'rerank_ms', label: t('search.diagTimingRerank') },
  ]
  const total = Number(timing.total_ms || 0)
  return entries
    .filter(e => timing[e.key] !== undefined && timing[e.key] !== null)
    .map(e => {
      const ms = Number(timing[e.key] || 0)
      return { key: e.key, label: e.label, ms, pct: total > 0 ? Math.min(100, Math.round((ms / total) * 100)) : 0 }
    })
})

const diagRerankText = computed(() => {
  const r = diagRerank.value
  if (!r) return ''
  const parts = [
    `${t('search.diagModel')}: ${r.model || '—'}`,
    `${t('search.diagApplied')}: ${r.applied ? t('search.yes') : t('search.no')}`,
    `${t('search.diagDroppedCount')}: ${r.dropped ?? 0}`,
    `ms: ${r.ms ?? '—'}`,
  ]
  if (r.error) parts.push(`${t('search.diagRerankError')}: ${r.error}`)
  return parts.join(' · ')
})
const diagAnswerabilityText = computed(() => {
  const a = diagAnswerability.value
  if (!a) return ''
  return `${t('search.diagWeight')}: ${fmtNum(a.weight, 2)} · ${t('search.diagQuestionType')}: ${a.question_type || '—'} · ${t('search.diagMeanSelected')}: ${fmtNum(a.mean_selected, 4)}`
})

/** Export the trace object as a downloadable pretty JSON file. */
const buildFallbackTrace = () => {
  const m: any = ghrMeta.value || {}
  return {
    version: 'ghr-v2.4-web-fallback',
    note: 'server trace field absent — assembled by the web UI from response metadata',
    fusion: m.fusion || m.retrieval?.fusion || '',
    query: m.query || lastQuery.value,
    scope: m.scope || null,
    discovery: m.scope?.discovery || null,
    searched: {
      kb_ids: m.trace?.searched?.kb_ids || m.scope?.kb_ids || [],
      kb_names: m.trace?.searched?.kb_names || m.scope?.kb_names || [],
    },
    steps: Array.isArray(m.trace?.steps) ? m.trace.steps : [],
    gate: m.retrieval?.content_gate || null,
    lanes: m.retrieval?.lanes || null,
    timing: m.retrieval?.timing || null,
    rerank: m.retrieval?.rerank || null,
    answerability: m.retrieval?.answerability || null,
    errors: Array.isArray(m.trace?.errors) ? m.trace.errors : [],
    route: m.route || null,
    confidence: m.confidence || null,
  }
}
const exportTrace = () => {
  const hasServerTrace = !!ghrMeta.value?.trace
  const trace = hasServerTrace ? ghrMeta.value.trace : buildFallbackTrace()
  try {
    const ts = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19)
    const blob = new Blob([JSON.stringify(trace, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `ghr-trace-${ts}.json`
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    URL.revokeObjectURL(url)
    message.success(hasServerTrace
      ? t('search.diagTraceExported')
      : `${t('search.diagTraceExported')} ${t('search.diagTraceFallback')}`)
  } catch (err: any) {
    message.error(err?.message || 'trace export failed')
  }
}

// ── Tenants & ACL (admin-only section) ──
const { user: authUser } = useAuth()
const isAdmin = computed(() => (authUser()?.role || '') === 'admin')

interface AclTenantDraft { key: string; label: string; rootsText: string }
interface AclBindingDraft { kind: 'id' | 'username' | 'role' | 'default'; value: string; tenantsText: string }
const aclLoading = ref(false)
const aclSaving = ref(false)
const aclError = ref('')
const aclResolved = ref<Record<string, any>>({})
const aclLoadedOnce = ref(false)
const aclDraft = ref<{ enabled: boolean; tenants: AclTenantDraft[]; bindings: AclBindingDraft[] }>({
  enabled: false,
  tenants: [],
  bindings: [],
})

const aclResolvedText = (key: string): string => {
  const r = aclResolved.value[String(key || '').trim()]
  if (!r) return ''
  const names = Array.isArray(r.roots)
    ? r.roots.map((x: any) => x?.name || x?.kb_id || '').filter(Boolean)
    : []
  return names.length > 0 ? `${names.join(', ')} (${r.kb_count ?? names.length})` : ''
}
const bindingPrincipal = (b: AclBindingDraft): string =>
  b.kind === 'default' ? 'default' : `${b.kind}:${(b.value || '').trim()}`
const addTenant = () => aclDraft.value.tenants.push({ key: '', label: '', rootsText: '' })
const removeTenant = (i: number) => aclDraft.value.tenants.splice(i, 1)
const addBinding = () => aclDraft.value.bindings.push({ kind: 'username', value: '', tenantsText: '*' })
const removeBinding = (i: number) => aclDraft.value.bindings.splice(i, 1)

/** Lazy-load the ACL config the first time an admin expands the panel. */
const onAclExpand = (keys: string | string[]) => {
  const list = Array.isArray(keys) ? keys : [keys]
  if (!aclLoadedOnce.value && list.includes('acl')) loadAcl()
}

const loadAcl = async () => {
  aclLoading.value = true
  aclError.value = ''
  try {
    const res: any = await $fetch('/api/kb/acl')
    const acl = res?.acl || {}
    const tenantsObj = acl.tenants && typeof acl.tenants === 'object' ? acl.tenants : {}
    const bindingsObj = acl.bindings && typeof acl.bindings === 'object' ? acl.bindings : {}
    aclDraft.value = {
      enabled: Boolean(acl.enabled),
      tenants: Object.entries(tenantsObj).map(([key, v]: [string, any]) => ({
        key,
        label: String(v?.label || ''),
        rootsText: Array.isArray(v?.roots) ? v.roots.join('\n') : '',
      })),
      bindings: Object.entries(bindingsObj).map(([principal, v]: [string, any]) => {
        const list: string[] = Array.isArray(v) ? v : []
        if (principal === 'default') {
          return { kind: 'default' as const, value: '', tenantsText: list.join(',') }
        }
        const idx = principal.indexOf(':')
        const rawKind = idx > 0 ? principal.slice(0, idx) : 'id'
        const kind: AclBindingDraft['kind'] = rawKind === 'username' || rawKind === 'role' ? rawKind : 'id'
        return { kind, value: idx > 0 ? principal.slice(idx + 1) : principal, tenantsText: list.join(',') }
      }),
    }
    aclResolved.value = res?.resolved && typeof res.resolved === 'object' ? res.resolved : {}
    aclLoadedOnce.value = true
  } catch (err: any) {
    const data = err?.data
    aclError.value = String(data?.message || data?.detail || err?.message || t('acl.loadFailed'))
  } finally {
    aclLoading.value = false
  }
}

const saveAcl = async () => {
  aclSaving.value = true
  aclError.value = ''
  try {
    const tenants: Record<string, { label: string; roots: string[] }> = {}
    for (const tn of aclDraft.value.tenants) {
      const key = tn.key.trim()
      if (!key) continue
      tenants[key] = {
        label: tn.label.trim(),
        roots: tn.rootsText.split('\n').map(s => s.trim()).filter(Boolean),
      }
    }
    const bindings: Record<string, string[]> = {}
    for (const b of aclDraft.value.bindings) {
      const tenantList = b.tenantsText.split(/[,;\n]/).map(s => s.trim()).filter(Boolean)
      if (b.kind === 'default') {
        bindings.default = tenantList
        continue
      }
      if (!b.value.trim()) continue
      bindings[bindingPrincipal(b)] = tenantList
    }
    await $fetch('/api/kb/acl', {
      method: 'PUT',
      body: { enabled: aclDraft.value.enabled, tenants, bindings },
    })
    message.success(t('acl.saved'))
    await loadAcl() // re-sync from canonical server state
  } catch (err: any) {
    const data = err?.data
    const msg = String(data?.message || data?.detail || err?.message || t('acl.saveFailed'))
    aclError.value = msg
    message.error(msg)
  } finally {
    aclSaving.value = false
  }
}

const catalog = ref<any[]>([])
const allTags = ref<string[]>([])
const searchResults = ref<any[]>([])
const activeKb = ref<any | null>(null)
const kbDocuments = ref<any[]>([])
const subKbList = ref<any[]>([])
const verificationMap = ref<Record<string, { relevant: boolean; reason: string }>>({})

// Preview
const previewOpen = ref(false)
const previewTitle = ref('')
const previewContent = ref('')
const previewLoading = ref(false)
const previewTruncated = ref(false)
const previewPath = ref('')
const previewOffset = ref(0)

// ── Markdown preview rendering ──
/** Detect if the previewed file is a markdown document. */
const isPreviewMarkdown = computed(() => {
  const path = (previewPath.value || '').toLowerCase()
  return path.endsWith('.md') || path.endsWith('.markdown')
})

/** Rendered markdown HTML (with syntax highlighting + KaTeX math). */
const renderedPreview = computed(() => {
  if (!isPreviewMarkdown.value || !previewContent.value) return ''
  try {
    return renderMarkdown(previewContent.value)
  } catch {
    return previewContent.value
  }
})

// ── Mermaid diagram rendering ──
const { initMermaid } = useMarkdownRenderer()

function renderPreviewMermaid() {
  nextTick(async () => {
    await nextTick()
    const el = document.querySelector('.preview-content-md .markdown-body')
    if (!el) return
    try {
      await initMermaid(el as HTMLElement)
    } catch (err) {
      console.debug('Search preview mermaid init skipped:', err)
    }
  })
}

// Trigger mermaid rendering when markdown content changes
watch([renderedPreview, previewOpen], () => {
  if (previewOpen.value && isPreviewMarkdown.value) {
    renderPreviewMermaid()
  }
})

const formatLanes = (lanes: Record<string, number> | undefined | null): string => {
  if (!lanes) return '—'
  return Object.entries(lanes).map(([k, v]) => `${k}:${v}`).join(', ')
}

const kbOptions = computed(() => catalog.value.map(kb => ({ value: kb.kbId, label: kb.name })))

const getScoreColor = (score: number): string => {
  if (score >= 0.75) return '#10b981'
  if (score >= 0.5) return '#2563eb'
  if (score >= 0.3) return '#f59e0b'
  return '#f43f5e'
}

const showCatalog = async () => {
  goBackToCatalog()
  if (catalog.value.length === 0) {
    catalog.value = await docManager.fetchCatalog()
  }
}

const toggleTagFilter = async (tag: string) => {
  if (selectedTag.value === tag) {
    selectedTag.value = ''
  } else {
    selectedTag.value = tag
    // Search by tag
    loading.value = true
    view.value = 'results'
    searchResults.value = await advancedSearch.searchByTag(tag, selectedKbId.value)
    loading.value = false
  }
}

const handleSearch = async () => {
  const q = searchQuery.value.trim()
  if (!q) {
    view.value = 'catalog'
    return
  }
  view.value = 'results'
  resultsTab.value = 'list'
  loading.value = true
  verificationMap.value = {}
  ghrMeta.value = null
  scopeForbidden.value = null
  searchError.value = null
  lastQuery.value = q
  const startTime = Date.now()
  try {
    // GHR v2 is the single retrieval policy for the Web UI.
    const res = await advancedSearch.hierSearch(q, {
      topK: topK.value,
      kbId: selectedKbId.value || '',
      rerank: optRerankTouched.value ? optRerank.value : undefined,
      gateMode: optGateMode.value,
      scopeDiscovery: optScopeDiscovery.value,
      discoveryTopK: optDiscoveryTopK.value ?? undefined,
    })
    searchResults.value = res.hits
    ghrMeta.value = {
      route: res.route,
      retrieval: res.retrieval,
      scope: res.scope,
      policy: res.policy,
      fusion: res.fusion,
      confidence: res.confidence,
      abstain_recommended: res.abstain_recommended,
      trace: res.trace,
      requested_scope: selectedKbId.value || '',
      query: q,
    }
    if (res.errorCode === 'scope_forbidden' || res.status === 403) {
      scopeForbidden.value = { detail: res.errorDetail || res.error || '', scope: res.errorScope || null }
      message.error(t('search.scopeForbidden'))
    } else if (res.error || res.degraded) {
      // Upstream GHR lane failure: surface an explicit error state with a
      // retry action instead of falling through to the "no results" empty state.
      searchError.value = {
        code: res.errorCode || 'GHR_UNAVAILABLE',
        retryable: res.retryable !== false,
        message: res.error || '',
      }
      message.error(res.error || t('search.ghrUnavailable'))
    }
    searchDuration.value = Date.now() - startTime

    // Build search results relation graph
    searchGraphData.value = graphComposable.buildGraphFromSearchResults(searchResults.value)
    initSearchGraphSimulation()

    // Auto content verification
    if (autoVerifyContent.value && searchResults.value.length > 0) {
      await verifyResults(q)
    }
  } catch (err: any) {
    message.error(err.message || 'Search failed')
  } finally {
    loading.value = false
  }
}

// -- Search results graph visualization --
const initSearchGraphSimulation = () => {
  const W = searchGraphWidth.value, H = searchGraphHeight.value
  searchGraphNodes.value = searchGraphData.value.nodes.map(n => ({
    ...n,
    x: W / 2 + (Math.random() - 0.5) * 250,
    y: H / 2 + (Math.random() - 0.5) * 250,
    vx: 0, vy: 0,
  }))
  startSearchGraphSim()
}
const startSearchGraphSim = () => {
  let tick = 0
  const maxTicks = 250
  const loop = () => {
    tick++
    stepSearchGraphSim()
    if (tick > maxTicks) return
    searchGraphAnimId = requestAnimationFrame(loop)
  }
  loop()
}
const stopSearchGraphSim = () => {
  if (searchGraphAnimId) { cancelAnimationFrame(searchGraphAnimId); searchGraphAnimId = null }
}
const stepSearchGraphSim = () => {
  const nodes = searchGraphNodes.value
  const edges = searchGraphData.value.edges
  if (nodes.length === 0) return
  const alpha = 0.3, repulsion = 500, linkDist = 70, linkStr = 0.1, centerStr = 0.02
  const W = searchGraphWidth.value, H = searchGraphHeight.value
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const dx = nodes[i].x - nodes[j].x, dy = nodes[i].y - nodes[j].y
      let d = Math.sqrt(dx*dx + dy*dy); if (d < 1) d = 1
      const f = repulsion / (d*d)
      nodes[i].vx += (dx/d)*f*alpha; nodes[i].vy += (dy/d)*f*alpha
      nodes[j].vx -= (dx/d)*f*alpha; nodes[j].vy -= (dy/d)*f*alpha
    }
  }
  const nodeMap = new Map(nodes.map(n => [n.id, n]))
  for (const e of edges) {
    const s = nodeMap.get(e.source), t = nodeMap.get(e.target)
    if (!s || !t) continue
    const dx = t.x - s.x, dy = t.y - s.y
    let d = Math.sqrt(dx*dx + dy*dy); if (d < 1) d = 1
    const f = (d - linkDist) * linkStr
    s.vx += (dx/d)*f*alpha; s.vy += (dy/d)*f*alpha
    t.vx -= (dx/d)*f*alpha; t.vy -= (dy/d)*f*alpha
  }
  for (const n of nodes) {
    n.vx += (W/2 - n.x) * centerStr * alpha
    n.vy += (H/2 - n.y) * centerStr * alpha
    n.vx *= 0.85; n.vy *= 0.85
    n.x += n.vx; n.y += n.vy
    n.x = Math.max(30, Math.min(W - 30, n.x))
    n.y = Math.max(30, Math.min(H - 30, n.y))
  }
}
const searchGraphRenderedEdges = computed(() =>
  searchGraphData.value.edges.map(e => {
    const s = searchGraphNodes.value.find(n => n.id === e.source)
    const t = searchGraphNodes.value.find(n => n.id === e.target)
    return { ...e, x1: s?.x || 0, y1: s?.y || 0, x2: t?.x || 0, y2: t?.y || 0 }
  })
)
const searchGraphRelatedNodes = computed(() => {
  if (!searchGraphNodeSelected.value) return []
  const ids = new Set<string>()
  for (const e of searchGraphData.value.edges) {
    if (e.source === searchGraphNodeSelected.value.id) ids.add(e.target)
    if (e.target === searchGraphNodeSelected.value.id) ids.add(e.source)
  }
  return searchGraphNodes.value.filter(n => ids.has(n.id))
})
const getGraphNodeRadius = (node: any): number => {
  if (node.type === 'kb') return 14 + Math.min((node.doc_count || 0) / 5, 10)
  if (node.type === 'document') return 8
  return 6
}
const getGraphNodeFill = (node: any): string => {
  if (node.type === 'kb') return 'url(#sgKbGrad)'
  if (node.type === 'document') return 'url(#sgDocGrad)'
  return 'url(#sgTagGrad)'
}
const isSearchEdgeHighlighted = (edge: any): boolean => {
  const active = searchGraphNodeSelected.value || searchGraphNodeHovered.value
  if (!active) return false
  return edge.source === active.id || edge.target === active.id
}
const onSearchGraphMouseDown = (e: MouseEvent) => {
  searchGraphPanning.value = true
  searchGraphPanStart.value = { x: e.clientX, y: e.clientY, px: searchGraphPanX.value, py: searchGraphPanY.value }
}
const onSearchGraphMouseMove = (e: MouseEvent) => {
  if (!searchGraphPanning.value) return
  searchGraphPanX.value = searchGraphPanStart.value.px + (e.clientX - searchGraphPanStart.value.x)
  searchGraphPanY.value = searchGraphPanStart.value.py + (e.clientY - searchGraphPanStart.value.y)
}
const onSearchGraphMouseUp = () => { searchGraphPanning.value = false }
const onSearchGraphWheel = (e: WheelEvent) => {
  const d = e.deltaY > 0 ? 0.9 : 1.1
  searchGraphZoom.value = Math.max(0.2, Math.min(3, searchGraphZoom.value * d))
}
const viewDocInGraph = (path: string) => {
  const node = searchGraphNodes.value.find(n => n.id === `doc:${path}`)
  if (node) {
    searchGraphNodeSelected.value = node
    resultsTab.value = 'graph'
  }
}

// Content verification: read doc content, judge relevance
const verifyResults = async (query: string) => {
  const queryLower = query.toLowerCase()
  const keywords = queryLower.split(/\s+/).filter(w => w.length > 1)

  for (const hit of searchResults.value.slice(0, 5)) {
    const path = hit.path || hit.doc_id
    if (!path) continue
    try {
      const res = await docManager.readDocument(path, { limit: 50, maxChars: 5000 })
      const content = (res.content || '').toLowerCase()
      const hasKeyword = keywords.some(kw => content.includes(kw))
      const hasContent = content.length > 50
      if (hasKeyword && hasContent) {
        verificationMap.value[path] = { relevant: true, reason: 'Content contains keywords - verified' }
      } else if (hasContent) {
        verificationMap.value[path] = { relevant: true, reason: 'Content is substantial, likely relevant' }
      } else {
        verificationMap.value[path] = { relevant: false, reason: 'Content too short or no keyword match' }
      }
    } catch {
      verificationMap.value[path] = { relevant: false, reason: 'Unable to read document content' }
    }
  }
}

/** Filter out sub-KB entries from document list (they appear as file_type='knowledge-base' in YAML). */
const filterRealDocs = (docs: any[]): any[] =>
  docs.filter(d => d.file_type !== 'knowledge-base' && !(d.metadata?.isKnowledgeBase))

const openKb = async (kb: any) => {
  // Push current KB to navigation history for breadcrumb
  if (activeKb.value) {
    kbNavHistory.value.push(activeKb.value)
  }
  activeKb.value = kb
  view.value = 'kb-docs'
  loading.value = true
  // Fetch both sub-KBs and documents in parallel
  const [subKbs, docs] = await Promise.all([
    docManager.fetchSubCatalog(kb.kbId),
    docManager.fetchDocuments(kb.kbId),
  ])
  subKbList.value = subKbs
  kbDocuments.value = filterRealDocs(docs)
  loading.value = false
}

const navigateToKb = async (kb: any) => {
  // Navigate to a KB from breadcrumb — truncate history
  const idx = kbNavHistory.value.findIndex(k => k.kbId === kb.kbId)
  if (idx !== -1) {
    kbNavHistory.value = kbNavHistory.value.slice(0, idx)
  }
  activeKb.value = kb
  view.value = 'kb-docs'
  loading.value = true
  const [subKbs, docs] = await Promise.all([
    docManager.fetchSubCatalog(kb.kbId),
    docManager.fetchDocuments(kb.kbId),
  ])
  subKbList.value = subKbs
  kbDocuments.value = filterRealDocs(docs)
  loading.value = false
}

const goBackToCatalog = () => {
  kbNavHistory.value = []
  activeKb.value = null
  subKbList.value = []
  kbDocuments.value = []
  view.value = 'catalog'
}

const goBackOneLevel = async () => {
  if (kbNavHistory.value.length > 0) {
    const prevKb = kbNavHistory.value.pop()
    activeKb.value = prevKb
    view.value = 'kb-docs'
    loading.value = true
    const [subKbs, docs] = await Promise.all([
      docManager.fetchSubCatalog(prevKb.kbId),
      docManager.fetchDocuments(prevKb.kbId),
    ])
    subKbList.value = subKbs
    kbDocuments.value = filterRealDocs(docs)
    loading.value = false
  } else {
    goBackToCatalog()
  }
}

const togglePreview = async (path: string) => {
  if (previewOpen.value && previewPath.value === path) {
    previewOpen.value = false
    return
  }
  previewPath.value = path
  previewTitle.value = path.split(/[\\/]/).pop() || path
  previewOffset.value = 0
  previewContent.value = ''
  previewOpen.value = true
  await loadPreview()
}

const loadPreview = async () => {
  previewLoading.value = true
  try {
    const res = await docManager.readDocument(previewPath.value, {
      offset: previewOffset.value,
      limit: 200,
      maxChars: 30000,
    })
    previewContent.value += res.content
    previewOffset.value += 200
  } catch (err: any) {
    message.error(err?.message || 'Failed to load document')
    previewOpen.value = false
  } finally {
    previewLoading.value = false
  }
}

const loadMorePreview = () => loadPreview()

const handleReindex = async () => {
  reindexing.value = true
  try {
    const res = await advancedSearch.reindex({ force: false })
    message.success(res.message || t('search.rebuildSuccess') || 'Index rebuilt successfully')
  } catch (err: any) {
    message.error(err.message || t('search.rebuildFailed') || 'Failed to rebuild index')
  } finally {
    reindexing.value = false
  }
}

onMounted(async () => {
  try {
    allTags.value = await docManager.fetchAllTags()
    catalog.value = await docManager.fetchCatalog()
  } catch (err: any) {
    message.error(err?.message || t('search.initFailed') || 'Initialization failed, check backend service')
  }
  if (searchGraphContainerRef.value) {
    const rect = searchGraphContainerRef.value.getBoundingClientRect()
    searchGraphWidth.value = rect.width
    searchGraphHeight.value = Math.max(400, rect.height)
  }
})
onUnmounted(() => {
  stopSearchGraphSim()
})
</script>

<style scoped>
.kb-search-page { position: relative; min-height: calc(100vh - 110px); color: var(--kb-fg); animation: kb-fade-in 0.4s var(--kb-ease-out); }

/* Page header */
.page-header { margin-bottom: 24px; animation: kb-fade-up 0.5s var(--kb-ease-out) both; }
.header-content { display: flex; justify-content: space-between; align-items: center; }
.header-left { display: flex; align-items: center; gap: 16px; }
.header-icon { width: 54px; height: 54px; border-radius: 15px; display: grid; place-items: center; font-size: 25px; color: #fff; background: linear-gradient(135deg, var(--kb-primary), var(--kb-gold-deep)); box-shadow: var(--kb-shadow-primary); }
.header-text h1 { font-size: 26px; font-weight: 700; color: var(--kb-fg); margin: 0 0 3px; letter-spacing: -0.5px; font-family: var(--kb-font-serif); }
.header-text p { font-size: 14px; color: var(--kb-fg-3); margin: 0; }
.header-actions { display: flex; gap: 10px; }
.action-btn { height: 40px; padding: 0 18px; border-radius: 11px; font-size: 14px; display: flex; align-items: center; gap: 7px; }

/* Search Card */
.search-card { background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius-lg); padding: 22px; box-shadow: var(--kb-shadow-md); margin-bottom: 24px; animation: kb-fade-up 0.55s 0.05s var(--kb-ease-out) both; }

.mode-bar { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
.mode-label { font-size: 13px; font-weight: 600; color: var(--kb-fg-2); }

.search-row { margin-bottom: 16px; }
.search-row :deep(.ant-input-search-large .ant-input-affix-wrapper) { border-radius: 12px 0 0 12px; border-color: var(--kb-border-strong); height: 52px; }
.search-row :deep(.ant-input-search-large .ant-input-affix-wrapper:hover),
.search-row :deep(.ant-input-search-large .ant-input-affix-wrapper-focused) { border-color: var(--kb-gold); box-shadow: 0 0 0 3px rgba(212, 175, 106, 0.15); }
.search-row :deep(.ant-input-search-large .ant-btn) { height: 52px; border-radius: 0 12px 12px 0; font-weight: 600; }

.options-bar { display: flex; gap: 24px; flex-wrap: wrap; margin-bottom: 12px; }
.option-group { display: flex; align-items: center; gap: 8px; }
.option-label { font-size: 12px; color: var(--kb-fg-3); font-weight: 600; }

.tag-bar { display: flex; align-items: flex-start; gap: 8px; padding-top: 12px; border-top: 1px solid var(--kb-border); }
.tag-label { font-size: 12px; color: var(--kb-fg-3); font-weight: 600; flex-shrink: 0; margin-top: 4px; }
.tag-list { display: flex; flex-wrap: wrap; gap: 6px; }
.quick-tag { cursor: pointer; transition: all 0.2s; }
.quick-tag:hover { background: var(--kb-primary-soft); border-color: var(--kb-primary); }
.quick-tag.active { background: var(--kb-primary) !important; color: #fff !important; border-color: var(--kb-primary) !important; }

/* Result Statistics */
.results-summary { display: flex; justify-content: space-between; align-items: center; padding: 0 0 16px; }
.summary-left { display: flex; align-items: center; gap: 12px; }
.summary-count { font-size: 14px; font-weight: 700; color: var(--kb-fg); }
.summary-time { font-size: 12px; color: var(--kb-fg-mute); font-family: var(--kb-font-mono); }

/* KB Grid */
.kb-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 18px; }
.kb-card { display: flex; gap: 16px; padding: 22px; border-radius: var(--kb-radius-lg); background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); box-shadow: var(--kb-shadow-sm); cursor: pointer; transition: all var(--kb-dur) var(--kb-ease); animation: kb-fade-up 0.5s var(--kb-ease-out) both; }
.kb-card:hover { transform: translateY(-5px); box-shadow: var(--kb-shadow-lg); border-color: transparent; }
.kb-card-icon { flex-shrink: 0; width: 48px; height: 48px; border-radius: 13px; display: grid; place-items: center; font-size: 22px; color: #fff; background: linear-gradient(135deg, var(--kb-primary), var(--kb-gold-deep)); box-shadow: 0 2px 8px rgba(184, 71, 36, 0.2); }
.kb-card-body { flex: 1; min-width: 0; }
.kb-card-name { font-size: 16px; font-weight: 700; color: var(--kb-fg); margin-bottom: 5px; }
.kb-card-desc { font-size: 13px; color: var(--kb-fg-3); line-height: 1.55; margin-bottom: 12px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.kb-card-stat { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--kb-fg-3); background: var(--kb-bg-subtle); padding: 4px 10px; border-radius: 999px; }
.kb-card-stat :deep(.anticon) { color: var(--kb-primary); }

/* Breadcrumb */
.breadcrumb-bar { display: flex; align-items: center; gap: 8px; padding: 12px 18px; background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius); margin-bottom: 16px; flex-wrap: wrap; }
.breadcrumb-bar :deep(.ant-btn-link) { color: var(--kb-primary); font-weight: 600; padding: 0; height: auto; }
.breadcrumb-sep { color: var(--kb-fg-mute); }
.breadcrumb-current { font-weight: 700; color: var(--kb-fg); }

/* Section Title */
.section-title { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 700; color: var(--kb-fg); margin-bottom: 14px; }
.section-title :deep(.anticon) { color: var(--kb-primary); }

/* Sub-KB Area */
.sub-kb-section { margin-bottom: 28px; }
.sub-kb-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; }
.sub-kb-card { display: flex; align-items: center; gap: 14px; padding: 18px; border-radius: var(--kb-radius-lg); background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); box-shadow: var(--kb-shadow-sm); cursor: pointer; transition: all var(--kb-dur) var(--kb-ease); }
.sub-kb-card:hover { transform: translateY(-3px); box-shadow: var(--kb-shadow-md); border-color: var(--kb-gold); }
.sub-kb-card-icon { flex-shrink: 0; width: 42px; height: 42px; border-radius: 11px; display: grid; place-items: center; font-size: 20px; color: #fff; background: linear-gradient(135deg, var(--kb-primary), var(--kb-gold-deep)); }
.sub-kb-card-body { flex: 1; min-width: 0; }
.sub-kb-card-name { font-size: 15px; font-weight: 700; color: var(--kb-fg); margin-bottom: 4px; }
.sub-kb-card-desc { font-size: 12.5px; color: var(--kb-fg-3); line-height: 1.5; margin-bottom: 8px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.sub-kb-card-stat { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--kb-fg-3); background: var(--kb-bg-subtle); padding: 3px 9px; border-radius: 999px; }
.sub-kb-card-stat :deep(.anticon) { color: var(--kb-primary); font-size: 11px; }
.sub-kb-card-arrow { flex-shrink: 0; color: var(--kb-fg-mute); font-size: 14px; transition: transform 0.2s; }
.sub-kb-card:hover .sub-kb-card-arrow { transform: translateX(4px); color: var(--kb-primary); }

/* Document Area */
.doc-section { }

/* Document List */
.doc-list { display: flex; flex-direction: column; gap: 12px; }
.doc-item { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 16px 20px; background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius); box-shadow: var(--kb-shadow-xs); cursor: pointer; transition: all var(--kb-dur-fast) var(--kb-ease); }
.doc-item:hover { border-color: var(--kb-gold); box-shadow: var(--kb-shadow-md); transform: translateX(4px); }
.doc-item-main { display: flex; align-items: center; gap: 14px; flex: 1; min-width: 0; }
.doc-icon { font-size: 22px; color: var(--kb-primary); flex-shrink: 0; }
.doc-info { min-width: 0; }
.doc-name { font-size: 15px; font-weight: 600; color: var(--kb-fg); margin-bottom: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.doc-desc { font-size: 13px; color: var(--kb-fg-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.doc-item-side { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
.doc-tags-mini { display: flex; gap: 4px; }

/* Search Result Cards */
.results-list { display: flex; flex-direction: column; gap: 16px; }
.result-card { display: flex; gap: 16px; padding: 20px; background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius-lg); box-shadow: var(--kb-shadow-sm); transition: all 0.25s; animation: kb-fade-up 0.4s var(--kb-ease-out) both; }
.result-card:hover { border-color: var(--kb-gold); box-shadow: var(--kb-shadow-lg); transform: translateY(-2px); }
.result-rank { width: 36px; height: 36px; border-radius: 10px; display: grid; place-items: center; font-size: 14px; font-weight: 800; color: var(--kb-primary); background: var(--kb-primary-soft); flex-shrink: 0; }
.result-body { flex: 1; min-width: 0; }
.result-header { display: flex; align-items: flex-start; gap: 12px; cursor: pointer; }
.result-icon { font-size: 20px; color: var(--kb-gold-deep); flex-shrink: 0; margin-top: 2px; }
.result-info { flex: 1; min-width: 0; }
.result-name { font-size: 15px; font-weight: 700; color: var(--kb-fg); margin-bottom: 4px; }
.result-desc { font-size: 13px; color: var(--kb-fg-3); line-height: 1.5; }
.result-preview { margin-top: 12px; padding: 10px 14px; background: var(--kb-bg-subtle); border-radius: var(--kb-radius-sm); font-size: 12.5px; color: var(--kb-fg-2); line-height: 1.6; border-left: 3px solid var(--kb-gold); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }

.result-scores { display: flex; gap: 20px; flex-wrap: wrap; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--kb-border); }
.score-group { display: flex; align-items: center; gap: 6px; }
.score-label { font-size: 11px; color: var(--kb-fg-mute); font-weight: 600; text-transform: uppercase; }
.score-value { font-size: 12px; color: var(--kb-fg-2); font-family: var(--kb-font-mono); font-weight: 600; }

.result-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.result-path { font-size: 11px; color: var(--kb-fg-mute); font-family: var(--kb-font-mono); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 300px; }

.verify-status { display: flex; align-items: center; gap: 6px; margin-top: 10px; padding: 8px 12px; border-radius: var(--kb-radius-sm); font-size: 12px; }
.verify-pass { color: var(--kb-emerald); }
.verify-warn { color: var(--kb-amber); }
.verify-status:has(.verify-pass) { background: var(--kb-emerald-soft); }
.verify-status:has(.verify-warn) { background: var(--kb-amber-soft); }


/* Preview Drawer */
.preview-content { background: var(--kb-bg-subtle); border: 1px solid var(--kb-border); border-radius: var(--kb-radius); padding: 18px; }
.preview-content pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-family: var(--kb-font-mono); font-size: 13px; line-height: 1.7; color: var(--kb-fg-2); }
.preview-content-md { background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius); padding: 20px 24px; }
.preview-more { text-align: center; margin-top: 16px; }

/* Result Area Right Actions */
.summary-right { display: flex; align-items: center; gap: 14px; }

/* View Switcher */
.results-tab-switcher { display: flex; gap: 4px; padding: 3px; background: var(--kb-bg-subtle); border-radius: var(--kb-radius-sm); }
.tab-btn { display: flex; align-items: center; gap: 6px; padding: 6px 14px; border-radius: 6px; font-size: 13px; font-weight: 600; color: var(--kb-fg-3); cursor: pointer; transition: all 0.25s var(--kb-ease); }
.tab-btn:hover { color: var(--kb-fg); background: var(--kb-bg-elevated); }
.tab-btn.active { background: var(--kb-bg-elevated); color: var(--kb-primary); box-shadow: var(--kb-shadow-xs); }
.tab-btn :deep(.anticon) { font-size: 14px; }

/* ============ Advanced options collapse ============ */
.advanced-collapse { margin-top: 2px; background: transparent; }
.advanced-collapse :deep(.ant-collapse-header) { padding: 4px 0; color: var(--kb-fg-3); font-size: 12.5px; font-weight: 600; }
.advanced-collapse :deep(.ant-collapse-content) { background: transparent; border: none; }
.advanced-collapse :deep(.ant-collapse-content-box) { padding: 4px 0 8px; }
.advanced-bar { margin-bottom: 0; }

/* ============ Retrieval diagnostics panel ============ */
.diag-collapse, .acl-collapse { background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius-lg); box-shadow: var(--kb-shadow-sm); margin-bottom: 16px; overflow: hidden; }
.diag-collapse :deep(.ant-collapse-header), .acl-collapse :deep(.ant-collapse-header) { align-items: center; }
.diag-panel-title { display: inline-flex; align-items: center; gap: 8px; font-size: 13.5px; font-weight: 700; color: var(--kb-fg); }
.diag-panel-title :deep(.anticon) { color: var(--kb-primary); }
.diag-export-btn { padding: 0 8px; }
.diag-collapse :deep(.ant-collapse-content), .acl-collapse :deep(.ant-collapse-content) { border-top: 1px solid var(--kb-border); }
.diag-section { padding: 12px 0; border-top: 1px dashed var(--kb-border); }
.diag-section:first-of-type { border-top: none; padding-top: 4px; }
.diag-section-title { display: flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 700; color: var(--kb-fg-2); margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.3px; }
.diag-section-title :deep(.anticon) { color: var(--kb-primary); }
.diag-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 6px 20px; }
.diag-item { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
.diag-k { font-size: 11.5px; color: var(--kb-fg-mute); font-weight: 600; flex-shrink: 0; }
.diag-v { font-size: 12.5px; color: var(--kb-fg); word-break: break-all; }
.diag-line { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
.diag-mono { font-family: var(--kb-font-mono); font-size: 12px; }
.diag-strong { font-weight: 600; color: var(--kb-fg); font-size: 12.5px; }
.diag-muted { font-size: 12px; color: var(--kb-fg-mute); }
.diag-table { margin-top: 8px; }
.diag-dropped { margin-top: 8px; }
.diag-dropped-title { font-size: 12px; font-weight: 700; color: var(--kb-amber); margin-bottom: 6px; }
.diag-dropped-row { display: flex; align-items: center; gap: 12px; padding: 5px 10px; background: var(--kb-bg-subtle); border-radius: var(--kb-radius-sm); margin-bottom: 4px; }
.diag-timing-row { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
.diag-timing-label { width: 90px; flex-shrink: 0; font-size: 12px; color: var(--kb-fg-2); font-weight: 600; text-align: right; }
.diag-timing-track { flex: 1; height: 10px; background: var(--kb-bg-subtle); border-radius: 999px; overflow: hidden; }
.diag-timing-fill { height: 100%; background: linear-gradient(90deg, var(--kb-primary), var(--kb-gold)); border-radius: 999px; min-width: 2px; transition: width 0.4s var(--kb-ease); }
.diag-timing-ms { width: 90px; flex-shrink: 0; text-align: right; color: var(--kb-fg-2); }

/* ============ Tenants & ACL admin editor ============ */
.acl-desc { font-size: 12.5px; color: var(--kb-fg-3); margin: 0 0 12px; }
.acl-toolbar { display: flex; align-items: center; gap: 14px; margin-bottom: 16px; flex-wrap: wrap; }
.acl-section-title { font-size: 13px; font-weight: 700; color: var(--kb-fg); margin-bottom: 10px; }
.acl-tenant-row, .acl-binding-row { display: flex; align-items: flex-start; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }
.acl-binding-row { align-items: center; }
.acl-input-key { width: 160px; }
.acl-input-label { width: 180px; }
.acl-roots-wrap { flex: 1; min-width: 260px; }
.acl-resolved { margin-top: 4px; font-size: 11.5px; color: var(--kb-fg-mute); word-break: break-all; }
.acl-input-kind { width: 120px; }
.acl-input-tenants { width: 260px; }
.acl-principal { font-size: 11.5px; color: var(--kb-fg-mute); }

/* ============ Search Results Relation Graph View ============ */
.search-graph-view { animation: kb-fade-in 0.3s var(--kb-ease-out); }
.search-graph-layout { display: grid; grid-template-columns: 1fr 320px; gap: 16px; }

.search-graph-canvas { position: relative; background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius-lg); box-shadow: var(--kb-shadow-md); overflow: hidden; min-height: 500px; height: calc(100vh - 340px); }
.search-graph-canvas svg { display: block; cursor: grab; }
.search-graph-canvas svg:active { cursor: grabbing; }

/* Toolbar (reuses knowledge-graph page style) */
.graph-toolbar { position: absolute; top: 12px; right: 12px; z-index: 10; display: flex; align-items: center; gap: 4px; padding: 5px 8px; background: rgba(255,255,255,0.92); backdrop-filter: blur(10px); border: 1px solid var(--kb-border); border-radius: 10px; box-shadow: var(--kb-shadow-sm); }
.tool-btn { width: 30px; height: 30px; display: grid; place-items: center; color: var(--kb-fg-3); border-radius: 6px; transition: all 0.2s; }
.tool-btn:hover { background: var(--kb-primary-tint); color: var(--kb-primary); }

/* Legend */
.graph-legend { position: absolute; bottom: 12px; left: 12px; z-index: 10; display: flex; gap: 12px; padding: 7px 14px; background: rgba(255,255,255,0.92); backdrop-filter: blur(10px); border: 1px solid var(--kb-border); border-radius: 10px; box-shadow: var(--kb-shadow-sm); }
.legend-item { display: flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--kb-fg-2); font-weight: 600; }
.legend-dot { width: 10px; height: 10px; border-radius: 50%; }
.kb-dot { background: linear-gradient(135deg, #4f7cff, #2563eb); }
.doc-dot { background: linear-gradient(135deg, #22d3ee, #06b6d4); }
.tag-dot { background: linear-gradient(135deg, #34d399, #10b981); }

/* Graph Empty State */
.graph-empty { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; }

/* SVG node animation */
.select-ring { animation: kb-pulse-ring 1.5s ease-out infinite; }

/* ============ Search Graph Detail Panel ============ */
.search-graph-detail { background: var(--kb-bg-elevated); border: 1px solid var(--kb-border); border-radius: var(--kb-radius-lg); box-shadow: var(--kb-shadow-md); padding: 18px; overflow-y: auto; max-height: calc(100vh - 340px); display: flex; flex-direction: column; gap: 14px; animation: kb-fade-up 0.3s var(--kb-ease-out); }
.search-graph-empty { display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; gap: 0; }

.sgd-header { display: flex; align-items: center; gap: 12px; }
.sgd-icon { width: 44px; height: 44px; border-radius: 12px; display: grid; place-items: center; font-size: 20px; color: #fff; flex-shrink: 0; }
.sgd-icon.icon-kb { background: linear-gradient(135deg, var(--kb-primary), #4f7cff); }
.sgd-icon.icon-document { background: linear-gradient(135deg, var(--kb-cyan), #22d3ee); }
.sgd-icon.icon-tag { background: linear-gradient(135deg, var(--kb-emerald), #34d399); }
.sgd-name { font-size: 16px; font-weight: 700; color: var(--kb-fg); margin: 0 0 4px; word-break: break-word; }
.type-tag { font-size: 11px !important; }
.type-kb { background: var(--kb-primary-soft) !important; color: var(--kb-primary-hover) !important; border-color: transparent !important; }
.type-document { background: var(--kb-cyan-soft) !important; color: #0891b2 !important; border-color: transparent !important; }
.type-tag { background: var(--kb-emerald-soft) !important; color: #059669 !important; border-color: transparent !important; }

.sgd-desc { font-size: 13px; color: var(--kb-fg-3); line-height: 1.6; padding: 10px 12px; background: var(--kb-bg-subtle); border-radius: var(--kb-radius-sm); }
.sgd-meta { display: flex; flex-direction: column; gap: 4px; }
.sgd-meta .meta-label { font-size: 11px; color: var(--kb-fg-mute); text-transform: uppercase; letter-spacing: 0.4px; font-weight: 600; }
.sgd-meta span:last-child { font-size: 13px; color: var(--kb-fg); font-weight: 500; }
.mono-path { font-family: var(--kb-font-mono); font-size: 12px; word-break: break-all; }
.sgd-tags { display: flex; flex-wrap: wrap; gap: 4px; }

.sgd-related { border-top: 1px solid var(--kb-border); padding-top: 14px; display: flex; flex-direction: column; gap: 10px; }
.sgd-related-title { display: flex; align-items: center; gap: 6px; font-size: 13px; font-weight: 700; color: var(--kb-fg); }
.sgd-related-title :deep(.anticon) { color: var(--kb-primary); }
.sgd-related-list { display: flex; flex-direction: column; gap: 6px; max-height: 240px; overflow-y: auto; }
.sgd-related-item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; background: var(--kb-bg-subtle); border-radius: var(--kb-radius-sm); cursor: pointer; transition: all 0.2s; }
.sgd-related-item:hover { background: var(--kb-primary-tint); }
.sgd-related-icon { width: 26px; height: 26px; border-radius: 7px; display: grid; place-items: center; font-size: 12px; color: #fff; flex-shrink: 0; }
.sgd-related-icon.icon-kb { background: linear-gradient(135deg, var(--kb-primary), #4f7cff); }
.sgd-related-icon.icon-document { background: linear-gradient(135deg, var(--kb-cyan), #22d3ee); }
.sgd-related-icon.icon-tag { background: linear-gradient(135deg, var(--kb-emerald), #34d399); }
.sgd-related-item span { font-size: 12.5px; color: var(--kb-fg); font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

/* Graph Result Action Buttons */
.result-actions { margin-top: 10px; }
.result-actions :deep(.ant-btn-link) { padding: 0; height: auto; font-size: 12.5px; }

/* Responsive */
@media (max-width: 768px) {
  .options-bar { flex-direction: column; gap: 12px; }
  .result-scores { gap: 12px; }
  .search-graph-layout { grid-template-columns: 1fr; }
  .search-graph-canvas { min-height: 400px; height: 400px; }
  .search-graph-detail { max-height: 300px; }
  .results-summary { flex-direction: column; gap: 12px; align-items: flex-start; }
  .summary-right { flex-direction: column; gap: 8px; align-items: flex-start; }
  .diag-grid { grid-template-columns: 1fr; }
  .acl-input-key, .acl-input-label, .acl-input-kind, .acl-input-tenants { width: 100%; }
}

/* ============ Dark Mode Overrides ============ */
:global([data-theme='dark']) .graph-toolbar { background: rgba(22,27,34,0.95); }
:global([data-theme='dark']) .graph-legend { background: rgba(22,27,34,0.95); }
:global([data-theme='dark']) .type-document { color: var(--kb-cyan) !important; }
:global([data-theme='dark']) .type-tag { color: var(--kb-emerald) !important; }

</style>
