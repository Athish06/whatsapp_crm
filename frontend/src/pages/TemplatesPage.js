import React, { useState, useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { templatesAPI } from '../lib/api';
import { Plus, Trash2, FileText, X, Crown, AlertTriangle, User, Users, Copy, Edit2, Eye, ChevronDown, ChevronUp, Sparkles, ArrowLeft, ShoppingBag, Star } from 'lucide-react';
import { toast } from 'sonner';

/* ── Smart Variables (Synced with backend hydrate_template) ── */
const SMART_VARS = [
  { key: 'customer_name', label: 'Customer Name', group: 'Customer', example: 'Rahul Menon', fallback: 'Valued Customer', color: '#3ECF8E', desc: "Customer's full name" },
  { key: 'segment', label: 'Segment', group: 'Customer', example: 'VIP', fallback: 'Member', color: '#F59E0B', desc: 'RFM segment (VIP, At-Risk…)' },
  { key: 'shop_name', label: 'Shop Name', group: 'Customer', example: 'FreshMart Store', fallback: 'our store', color: '#22C55E', desc: 'Your shop name' },
  { key: 'favorite_category', label: 'Favorite Category', group: 'Behavior', example: 'Electronics', fallback: 'popular picks', color: '#8B5CF6', desc: 'Top category by weighted affinity' },
  { key: 'favorite_premium_product', label: 'Favorite Premium Product', group: 'Behavior', example: '4K Monitor', fallback: 'our premium collection', color: '#EC4899', desc: 'Top premium product in fav category' },
  { key: 'favorite_bulk_product', label: 'Favorite Bulk Product', group: 'Behavior', example: 'Rice 5kg', fallback: 'family value packs', color: '#3B82F6', desc: 'Top bulk product by quantity' },
  { key: 'second_favorite_premium_product', label: '2nd Premium Product', group: 'Behavior', example: 'Smart Watch', fallback: 'top upgrades', color: '#06B6D4', desc: 'Second highest premium product' },
  { key: 'recently_bought_product', label: 'Recently Bought', group: 'Behavior', example: 'Olive Oil', fallback: 'your recent favorites', color: '#10B981', desc: 'Most recent product bought' },
  { key: 'complementary_product', label: 'Complementary Product', group: 'Behavior', example: 'Burr Grinder', fallback: 'matching essentials', color: '#F97316', desc: 'Basket-Lift companion product' },
  { key: 'offer_title', label: 'Top #1 Offer Title', group: 'Offers', example: 'VIP Weekend Special', fallback: 'Exclusive Store Deals', color: '#A855F7', desc: 'Single highest-ranked offer title (use Offer List for all offers)' },
  { key: 'offer_discount', label: 'Top #1 Offer Discount', group: 'Offers', example: '20% OFF', fallback: 'Special Savings', color: '#F43F5E', desc: 'Single #1 matched discount (e.g. 20% OFF)' },
  { key: 'offer_product', label: 'Top #1 Offer Product', group: 'Offers', example: 'Wireless Mouse', fallback: 'featured items', color: '#14B8A6', desc: 'Product name(s) for #1 matched offer' },
  { key: 'offer_list', label: 'All Matched Offers (up to 5)', group: 'Offers', example: '🏷️ 20% off Rice\n🏷️ 15% off Oil', fallback: '', color: '#D946EF', desc: 'Multi-line list of ALL matched offers (Segment + Category + Product + Upsell)' },
  { key: 'offer_valid_until', label: 'Offer Expiry Date', group: 'Offers', example: '2026-12-31', fallback: 'limited time', color: '#EAB308', desc: 'Offer valid-until date' },
  { key: 'fixed_product', label: 'Fixed Spotlight Product', group: 'Fixed Campaign', example: 'Festive Gift Kit', fallback: 'Featured Product', color: '#60A5FA', desc: 'Product chosen in Fixed Campaign mode' },
];


/* ── Quick starter templates (with fallback + optional offer blocks) ── */
const QUICK_TEMPLATES = [
  {
    name: 'VIP Exclusive Offer', segment: 'vip',
    content: `Hi {{customer_name | Valued VIP}} 👑\n\nThank you for being a VIP Champion at {{shop_name | our store}}!\n\nYour top pick: *{{favorite_premium_product | our signature collection}}*\nPair it with *{{complementary_product | curated accessories}}* for an upgrade.\n{{#if offer_list}}\n🎁 *Your Exclusive VIP Offers:*\n{{offer_list}}\n{{/if}}\nReply YES to claim today!`
  },
  {
    name: 'Win-Back At-Risk', segment: 'at_risk',
    content: `Hi {{customer_name | Friend}}, we miss you at {{shop_name | our store}}! 😢\n\nIt's been a while since you grabbed *{{recently_bought_product | your favorites}}*.\n{{#if offer_title}}\n🔥 *{{offer_title}}*: Enjoy *{{offer_discount}}* on {{offer_product | selected picks}}!\n{{/if}}\n{{#if offer_list}}\n{{offer_list}}\n{{/if}}\nReply BACK to claim your welcome-back deal.`
  },
  {
    name: 'Bulk Buyer Deal', segment: 'potential_bulk',
    content: `Hello {{customer_name | Partner}}! 📦\n\nStock up on *{{favorite_bulk_product | your favorite value packs}}* at {{shop_name | our store}}!\n{{#if offer_list}}\n💥 *Bulk Offers For You:*\n{{offer_list}}\n{{/if}}\nReply BULK to lock in wholesale rates.`
  },
  {
    name: 'Loyalty & Fixed Spotlight', segment: 'loyal_frequent',
    content: `Hi {{customer_name | Loyal Member}} ⚡\n\nBecause you love *{{favorite_category | shopping with us}}*, we picked something special for you!\n{{#if fixed_product}}\n⭐ Featured Spotlight: *{{fixed_product}}* {{#if offer_discount}}({{offer_discount}}){{/if}}\n{{/if}}\n{{#if offer_list}}\n{{offer_list}}\n{{/if}}\nVisit us or reply to reserve yours!`
  },
];

const segments = [
  { value: 'all', label: 'All', icon: Users, color: '#6B7280' },
  { value: 'vip', label: 'VIP', icon: Crown, color: '#F59E0B' },
  { value: 'at_risk', label: 'At-Risk', icon: AlertTriangle, color: '#EF4444' },
  { value: 'potential_bulk', label: 'Potential (Bulk)', icon: ShoppingBag, color: '#8B5CF6' },
  { value: 'loyal_frequent', label: 'Loyal (Frequent)', icon: Star, color: '#3B82F6' },
  { value: 'boring', label: 'Occasional', icon: User, color: '#6B7280' },

];

/* ── WhatsApp Bubble (renders hydrated text) ── */
const WhatsAppBubble = ({ text }) => {
  if (!text) return <span className="text-white/40 italic">Start typing to preview…</span>;
  const lines = text.split('\n').map((line, i) => {
    const parts = line.split(/(\*[^*]+\*)/g);
    return (
      <span key={i}>
        {parts.map((p, j) =>
          p.startsWith('*') && p.endsWith('*') ? <strong key={j}>{p.slice(1, -1)}</strong> : p
        )}
        <br />
      </span>
    );
  });
  return <>{lines}</>;
};

/* ── Template Form (with real customer, strategy, offer & fallback preview) ── */
const TemplateForm = ({ initial, onSave, onCancel, saving, defaultShopId = '' }) => {
  const initSegments = (() => {
    if (Array.isArray(initial?.segments) && initial.segments.length > 0) return initial.segments;
    if (initial?.segment) return [initial.segment];
    return ['all'];
  })();

  const [form, setForm] = useState({
    name: initial?.name || '',
    content: initial?.content || '',
    segment: initial?.segment || initSegments[0] || 'all',
    segments: initSegments,
    shop_id: initial?.shop_id !== undefined ? (initial.shop_id || '') : (defaultShopId || ''),
  });
  const [showPreview, setShowPreview] = useState(true);
  const [showVarPopup, setShowVarPopup] = useState(false);
  const textareaRef = useRef(null);

  // Real preview state
  const [shops, setShops] = useState([]);
  const [selectedShop, setSelectedShop] = useState(initial?.shop_id || defaultShopId || '');
  const [previewData, setPreviewData] = useState(null);
  const [availableCustomers, setAvailableCustomers] = useState([]);
  const [selectedCustomerId, setSelectedCustomerId] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewWarning, setPreviewWarning] = useState('');

  // Preview offer/strategy simulator state
  const [shopOffers, setShopOffers] = useState([]);
  const [previewStrategy, setPreviewStrategy] = useState('automated');
  const [previewUpsell, setPreviewUpsell] = useState(false);
  const [previewFixedProduct, setPreviewFixedProduct] = useState('Festive Special Kit');
  const [previewOfferId, setPreviewOfferId] = useState('');

  // Load shops once
  useEffect(() => {
    const loadShops = async () => {
      try {
        const { shopsAPI } = await import('../lib/api');
        const res = await shopsAPI.list();
        const list = res.data.shops || [];
        setShops(list);
        if (!selectedShop && list.length > 0) setSelectedShop(list[0].id);
      } catch { /* ignore */ }
    };
    loadShops();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Load active offers when preview shop changes
  useEffect(() => {
    if (!selectedShop) { setShopOffers([]); return; }
    const loadOffers = async () => {
      try {
        const { offersAPI } = await import('../lib/api');
        const res = await offersAPI.list(selectedShop, true);
        setShopOffers(res.data.offers || []);
      } catch { setShopOffers([]); }
    };
    loadOffers();
  }, [selectedShop]);

  const previewSegment = (() => {
    const specific = (form.segments || []).filter(s => s && s !== 'all');
    if (specific.length > 0) return specific[0];
    return form.segment !== 'all' ? form.segment : '';
  })();

  // Fetch preview when shop / segment / content / customer / strategy changes
  useEffect(() => {
    if (!selectedShop || !form.content) { setPreviewData(null); return; }
    const timeout = setTimeout(async () => {
      setPreviewLoading(true);
      try {
        const { shopsAPI } = await import('../lib/api');
        const res = await shopsAPI.previewTemplate(selectedShop, {
          template_text: form.content,
          segment: previewSegment,
          customer_id: selectedCustomerId || undefined,
          offer_strategy: previewStrategy,
          ai_mode: previewStrategy === 'automated',
          fixed_product: previewStrategy === 'fixed' ? previewFixedProduct : undefined,
          offer_id: previewOfferId || undefined,
          enable_upsell: previewUpsell,
        });
        const d = res.data;
        setPreviewData(d);
        setAvailableCustomers(d.available_customers || []);
        if (!selectedCustomerId && d.used_customer?.customer_id) {
          setSelectedCustomerId(d.used_customer.customer_id);
        }
        setPreviewWarning(d.warning || '');
      } catch { setPreviewData(null); setPreviewWarning('Preview unavailable'); }
      finally { setPreviewLoading(false); }
    }, 450);
    return () => clearTimeout(timeout);
  }, [selectedShop, form.content, previewSegment, selectedCustomerId, previewStrategy, previewUpsell, previewFixedProduct, previewOfferId]);

  const toggleFormSegment = (segVal) => {
    setSelectedCustomerId(''); // Clear stale customer from previous segment
    setForm(f => {
      const curr = Array.isArray(f.segments) ? f.segments : [f.segment || 'all'];
      let next;
      if (segVal === 'all') {
        next = ['all'];
      } else {
        const withoutAll = curr.filter(s => s !== 'all');
        next = withoutAll.includes(segVal)
          ? withoutAll.filter(s => s !== segVal)
          : [...withoutAll, segVal];
        if (next.length === 0) next = ['all'];
      }
      return { ...f, segments: next, segment: next.length === 1 ? next[0] : 'all' };
    });
  };

  // Fallback offline preview if no shop selected
  const fallbackPreview = (() => {
    let t = form.content || '';
    t = t.replace(/\{\{\s*#if\s+\w+\s*\}\}([\s\S]*?)\{\{\s*\/if\s*\}\}/g, '$1');
    SMART_VARS.forEach(v => {
      t = t.replace(new RegExp(`\\{\\{\\s*${v.key}(?:\\s*\\|[^}]+)?\\s*\\}\\}`, 'g'), v.example);
    });
    return t;
  })();

  const displayText = previewData?.hydrated_text ?? fallbackPreview;

  const insertToken = (snippet) => {
    const ta = textareaRef.current;
    if (!ta) { setForm(f => ({ ...f, content: f.content + snippet })); return; }
    const s = ta.selectionStart, e = ta.selectionEnd;
    const next = form.content.substring(0, s) + snippet + form.content.substring(e);
    setForm(f => ({ ...f, content: next }));
    setTimeout(() => { ta.focus(); ta.setSelectionRange(s + snippet.length, s + snippet.length); }, 0);
  };

  const insertVar = (key, withFallback = false) => {
    const meta = SMART_VARS.find(v => v.key === key);
    if (withFallback && meta?.fallback) {
      insertToken(`{{${key} | ${meta.fallback}}}`);
    } else {
      insertToken(`{{${key}}}`);
    }
  };

  const insertOptionalOffersBlock = () => {
    insertToken(`\n{{#if offer_list}}\n🎁 *Your Exclusive Offers:*\n{{offer_list}}\n{{/if}}\n`);
  };

  /* ── Preview Widget ── */
  const PreviewWidget = () => (
    <div className="space-y-3">
      {/* Shop selector */}
      <div className="flex items-center gap-2">
        <select value={selectedShop} onChange={e => { setSelectedShop(e.target.value); setSelectedCustomerId(''); setPreviewOfferId(''); }}
          className="flex-1 bg-[#121212] border border-[#2E2E2E] rounded-lg px-2 py-1.5 text-xs outline-none">
          <option value="">Select shop for preview…</option>
          {shops.map(s => <option key={s.id} value={s.id}>{s.shop_name}</option>)}
        </select>
      </div>

      {/* Strategy + Upsell test bar */}
      {selectedShop && (
        <div className="bg-[#121212] border border-[#2E2E2E] rounded-lg p-2.5 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex bg-[#1C1C1C] p-0.5 rounded border border-[#2E2E2E] text-[10px]">
              <button type="button" onClick={() => setPreviewStrategy('automated')}
                className={`px-2 py-1 rounded ${previewStrategy === 'automated' ? 'bg-[#3ECF8E] text-black font-semibold' : 'text-muted-foreground'}`}>
                Automated
              </button>
              <button type="button" onClick={() => setPreviewStrategy('fixed')}
                className={`px-2 py-1 rounded ${previewStrategy === 'fixed' ? 'bg-[#3B82F6] text-white font-semibold' : 'text-muted-foreground'}`}>
                Fixed
              </button>
            </div>
            {previewStrategy === 'automated' && (
              <label className="flex items-center gap-1.5 text-[10px] text-muted-foreground cursor-pointer">
                <input type="checkbox" checked={previewUpsell} onChange={e => setPreviewUpsell(e.target.checked)} className="rounded border-[#2E2E2E]" />
                Test Upsell
              </label>
            )}
          </div>
          {previewStrategy === 'fixed' ? (
            <input
              type="text"
              value={previewFixedProduct}
              onChange={e => setPreviewFixedProduct(e.target.value)}
              placeholder="Fixed product name…"
              className="w-full bg-[#1C1C1C] border border-[#2E2E2E] rounded px-2 py-1 text-xs outline-none"
            />
          ) : shopOffers.length > 0 && (
            <select value={previewOfferId} onChange={e => setPreviewOfferId(e.target.value)}
              className="w-full bg-[#1C1C1C] border border-[#2E2E2E] rounded px-2 py-1 text-[11px] outline-none text-muted-foreground">
              <option value="">Auto-matched offer (Scored Engine)</option>
              {shopOffers.map(o => <option key={o.id} value={o.id}>Pin: {o.title}</option>)}
            </select>
          )}
        </div>
      )}

      {/* Customer toggle */}
      {availableCustomers.length > 0 && (
        <div>
          <p className="text-[10px] text-muted-foreground uppercase tracking-wider mb-1">Previewing as:</p>
          <select value={selectedCustomerId} onChange={e => setSelectedCustomerId(e.target.value)}
            className="w-full bg-[#121212] border border-[#2E2E2E] rounded-lg px-2 py-1.5 text-xs outline-none">
            {availableCustomers.map(c => (
              <option key={c.id} value={c.id}>{c.name} ({c.segment})</option>
            ))}
          </select>
        </div>
      )}

      {/* Warnings */}
      {previewWarning && (
        <div className="text-[10px] bg-yellow-500/10 text-yellow-400 border border-yellow-500/20 rounded-lg px-2 py-1.5">
          ⚠ {previewWarning}
        </div>
      )}
      {previewData?.tip && (
        <div className="text-[10px] bg-[#8B5CF6]/10 text-[#C4B5FD] border border-[#8B5CF6]/30 rounded-lg px-2 py-1.5">
          💡 {previewData.tip}
        </div>
      )}
      {previewData?.empty_variables_used?.length > 0 && (
        <div className="text-[10px] bg-[#3B82F6]/10 text-[#60A5FA] border border-[#3B82F6]/20 rounded-lg px-2 py-1.5">
          Tip: Add fallback for empty variable(s): {previewData.empty_variables_used.map(v => `{{${v} | …}}`).join(', ')}
        </div>
      )}

      {/* Customer badge & behavioral summary */}
      {previewData?.used_customer && (
        <div className="space-y-1">
          <div className="flex items-center justify-between gap-2 text-[10px]">
            <div className="flex items-center gap-2">
              <div className="w-5 h-5 rounded-full bg-[#3ECF8E]/20 flex items-center justify-center text-[#3ECF8E] font-bold">
                {previewData.used_customer.customer_name?.charAt(0) || '?'}
              </div>
              <span className="text-white font-medium">{previewData.used_customer.customer_name}</span>
              <span className="text-muted-foreground">· {previewData.used_customer.segment}</span>
            </div>
            {typeof previewData.matched_offers_count === 'number' && (
              <span className="px-1.5 py-0.5 rounded bg-[#3ECF8E]/15 text-[#3ECF8E] font-mono">
                {previewData.matched_offers_count} offer{previewData.matched_offers_count === 1 ? '' : 's'}
              </span>
            )}
          </div>
          {previewData.customer_insights_summary?.favorite_category && (
            <p className="text-[10px] text-muted-foreground pl-7">
              Fav: <span className="text-gray-200">{previewData.customer_insights_summary.favorite_category}</span>
              {previewData.customer_insights_summary.favorite_premium_product ? ` · Prem: ${previewData.customer_insights_summary.favorite_premium_product}` : ''}
              {previewData.customer_insights_summary.favorite_bulk_product ? ` · Bulk: ${previewData.customer_insights_summary.favorite_bulk_product}` : ''}
            </p>
          )}
        </div>
      )}

      {/* WhatsApp bubble */}
      <div className="bg-[#0B141A] rounded-xl p-4 border border-[#2E2E2E]" style={{
        backgroundImage: "url(\"data:image/svg+xml,%3Csvg width='40' height='40' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M0 38.59l2.83-2.83 1.41 1.41L1.41 40H0v-1.41z' fill='%231a2c38' fill-opacity='0.4'/%3E%3C/svg%3E\")"
      }}>
        <div className="max-w-[280px]">
          <div className="relative bg-[#005C4B] text-white text-sm px-4 py-3 rounded-xl rounded-tl-sm shadow-lg" style={{ whiteSpace: 'pre-wrap', lineHeight: 1.5 }}>
            {previewLoading
              ? <span className="text-white/40 animate-pulse">Loading real preview…</span>
              : <WhatsAppBubble text={displayText} />}
            <div className="text-[10px] text-white/50 text-right mt-1">
              {previewData ? 'Real Data ✓✓' : 'Example ✓✓'}
            </div>
            <div className="absolute top-0 -left-2 w-0 h-0 border-t-[10px] border-t-[#005C4B] border-l-[10px] border-l-transparent" />
          </div>
        </div>
      </div>
    </div>
  );

  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
      {/* Left: Form */}
      <div className="lg:col-span-2 space-y-5 bg-[#1C1C1C] border border-[#3ECF8E]/50 rounded-xl p-6">
        <div className="flex items-center justify-between">
          <h2 className="text-xl font-bold" style={{ fontFamily: 'Chivo, sans-serif' }}>
            {initial?.id ? 'Edit Template' : 'New Template'}
          </h2>
          <button onClick={onCancel} className="p-1.5 hover:bg-[#2E2E2E] rounded-md transition-colors">
            <X className="w-5 h-5 text-muted-foreground" />
          </button>
        </div>

        {/* Name + Shop Scope */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="md:col-span-2">
            <label className="block text-xs font-semibold text-muted-foreground uppercase tracking-wider mb-1.5">Template Name</label>
            <input
              value={form.name}
              onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
              placeholder="e.g., Pongal VIP Offer"
              className="w-full bg-[#121212] border border-[#2E2E2E] focus:border-[#3ECF8E] rounded-lg px-3 py-2.5 text-sm outline-none transition-colors"
            />
          </div>
          <div>
            <label className="block text-xs font-semibold text-muted-foreground uppercase tracking-wider mb-1.5">Shop Scope</label>
            <select
              value={form.shop_id}
              onChange={e => setForm(f => ({ ...f, shop_id: e.target.value }))}
              className="w-full bg-[#121212] border border-[#2E2E2E] focus:border-[#3ECF8E] rounded-lg px-3 py-2.5 text-sm outline-none transition-colors"
            >
              <option value="">All My Shops (Shared)</option>
              {shops.map(s => <option key={s.id} value={s.id}>{s.shop_name} only</option>)}
            </select>
          </div>
        </div>

        {/* Multi-Segment Selector */}
        <div>
          <label className="block text-xs font-semibold text-muted-foreground uppercase tracking-wider mb-1.5">
            Target Segment(s) <span className="font-normal normal-case text-white/40">· Select one or combine multiple</span>
          </label>
          <div className="flex flex-wrap gap-2">
            {segments.map(seg => {
              const Icon = seg.icon;
              const active = (form.segments || []).includes(seg.value);
              return (
                <button type="button" key={seg.value} onClick={() => toggleFormSegment(seg.value)}
                  className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium transition-all ${active ? 'border-current' : 'border-[#2E2E2E] text-muted-foreground hover:border-[#3E3E3E]'}`}
                  style={active ? { color: seg.color, borderColor: seg.color, backgroundColor: seg.color + '18' } : {}}>
                  <Icon className="w-3.5 h-3.5" />{seg.label}
                </button>
              );
            })}
          </div>
        </div>

        {/* Content */}
        <div>
          <div className="flex items-center justify-between mb-1.5">
            <label className="text-xs font-semibold text-muted-foreground uppercase tracking-wider">Message Content</label>
            <button onClick={() => setShowPreview(p => !p)}
              className="flex items-center gap-1 text-xs text-muted-foreground hover:text-white transition-colors">
              <Eye className="w-3.5 h-3.5" />{showPreview ? 'Hide' : 'Show'} Preview
            </button>
          </div>
          <textarea ref={textareaRef} value={form.content}
            onChange={e => setForm(f => ({ ...f, content: e.target.value }))}
            placeholder="Hi {{customer_name | Friend}}, check out {{offer_product | our featured picks}}!"
            rows={8}
            className="w-full bg-[#121212] border border-[#2E2E2E] focus:border-[#3ECF8E] rounded-lg p-3 text-sm outline-none resize-none transition-colors font-mono"
          />
          <div className="flex flex-wrap items-center justify-between gap-2 mt-1.5">
            <p className={`text-xs ${form.content.length > 700 ? 'text-yellow-400' : 'text-muted-foreground'}`}>
              {form.content.length} chars {form.content.length > 700 ? '· Long WhatsApp message' : ''} · Supports <code className="text-[#3ECF8E]">{'{{var | fallback}}'}</code> &amp; <code className="text-[#3ECF8E]">{'{{#if var}}…{{/if}}'}</code>
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={insertOptionalOffersBlock}
                className="flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium bg-[#8B5CF6]/10 text-[#C084FC] border border-[#8B5CF6]/30 rounded-lg hover:bg-[#8B5CF6]/20 transition-colors"
              >
                + Offers Block
              </button>
              <button
                type="button"
                onClick={() => setShowVarPopup(true)}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-[#3ECF8E]/10 text-[#3ECF8E] border border-[#3ECF8E]/30 rounded-lg hover:bg-[#3ECF8E]/20 transition-colors"
              >
                <Sparkles className="w-3.5 h-3.5" />Insert Variable
              </button>
            </div>
          </div>
        </div>

        {/* ── Variable Insertion Popup ── */}
        {showVarPopup && (
          <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
            <div className="bg-[#1C1C1C] border border-[#2E2E2E] rounded-xl p-6 max-w-md w-full max-h-[80vh] flex flex-col">
              <div className="flex items-center justify-between mb-4">
                <div className="flex items-center gap-2">
                  <Sparkles className="w-5 h-5 text-[#3ECF8E]" />
                  <h3 className="text-lg font-bold">Insert Variable</h3>
                  <span className="text-xs text-muted-foreground bg-[#2E2E2E] px-2 py-0.5 rounded-full">{SMART_VARS.length}</span>
                </div>
                <button onClick={() => setShowVarPopup(false)} className="p-1.5 hover:bg-[#2E2E2E] rounded-md transition-colors">
                  <X className="w-5 h-5 text-muted-foreground" />
                </button>
              </div>
              <div className="overflow-y-auto flex-1 space-y-1.5 pr-1">
                {SMART_VARS.map(v => (
                  <div
                    key={v.key}
                    className="w-full group flex items-start gap-3 p-2.5 rounded-lg hover:bg-[#2E2E2E]/60 transition-colors text-left"
                  >
                    <div className="w-2.5 h-2.5 rounded-full mt-1.5 flex-shrink-0" style={{ backgroundColor: v.color }} />
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center justify-between gap-2">
                        <code className="text-xs font-mono" style={{ color: v.color }}>{`{{${v.key}}}`}</code>
                        <div className="flex gap-1.5">
                          <button type="button" onClick={() => { insertVar(v.key, false); setShowVarPopup(false); }}
                            className="text-[10px] px-1.5 py-0.5 rounded bg-[#3ECF8E]/10 text-[#3ECF8E] hover:bg-[#3ECF8E]/20 font-medium">
                            + Plain
                          </button>
                          {v.fallback && (
                            <button type="button" onClick={() => { insertVar(v.key, true); setShowVarPopup(false); }}
                              className="text-[10px] px-1.5 py-0.5 rounded bg-[#3B82F6]/10 text-[#60A5FA] hover:bg-[#3B82F6]/20 font-medium">
                              + Fallback
                            </button>
                          )}
                        </div>
                      </div>
                      <p className="text-xs text-muted-foreground">{v.desc}</p>
                      <p className="text-[10px] text-white/40 italic">e.g. {v.example}</p>
                    </div>
                  </div>
                ))}
              </div>
              <div className="pt-3 mt-3 border-t border-[#2E2E2E]">
                <button onClick={() => setShowVarPopup(false)} className="w-full py-2 text-sm text-muted-foreground hover:text-white transition-colors">
                  Close
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Preview (inline on mobile) */}
        {showPreview && (
          <div className="lg:hidden">
            <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wider mb-2">Real Customer Preview</p>
            <PreviewWidget />
          </div>
        )}

        <div className="flex gap-3 pt-2">
          <button onClick={onCancel} className="px-5 py-2 text-sm text-muted-foreground hover:text-white border border-[#2E2E2E] rounded-lg transition-colors">Cancel</button>
          <button onClick={() => onSave(form)} disabled={saving || !form.name || !form.content}
            className="flex-1 py-2 text-sm bg-[#3ECF8E] text-black font-semibold rounded-lg hover:bg-[#32B37A] disabled:opacity-40 transition-colors">
            {saving ? 'Saving…' : initial?.id ? 'Save Changes' : 'Create Template'}
          </button>
        </div>
      </div>

      {/* Right: Variable sidebar + preview */}
      <div className="space-y-4">
        {/* Variables */}
        <div className="bg-[#1C1C1C] border border-[#2E2E2E] rounded-xl p-4">
          <div className="flex items-center gap-2 mb-3">
            <Sparkles className="w-4 h-4 text-[#3ECF8E]" />
            <span className="text-sm font-semibold">{SMART_VARS.length} Smart Variables</span>
          </div>
          <div className="space-y-1.5 max-h-[300px] overflow-y-auto pr-1">
            {SMART_VARS.map(v => (
              <div key={v.key} className="group flex items-start gap-2 p-2 rounded-lg hover:bg-[#2E2E2E]/60 transition-colors cursor-pointer"
                onClick={() => insertVar(v.key, Boolean(v.fallback))}>
                <div className="w-2 h-2 rounded-full mt-1.5 flex-shrink-0" style={{ backgroundColor: v.color }} />
                <div className="flex-1 min-w-0">
                  <div className="flex items-center justify-between gap-1">
                    <code className="text-xs font-mono" style={{ color: v.color }}>{`{{${v.key}}}`}</code>
                    <span className="text-[10px] text-[#3ECF8E] opacity-0 group-hover:opacity-100 transition-opacity font-medium">
                      {v.fallback ? '+ Fallback' : '+ Insert'}
                    </span>
                  </div>
                  <p className="text-[10px] text-muted-foreground truncate">{v.desc}</p>
                </div>
              </div>
            ))}
          </div>
        </div>

        {/* Live preview (desktop) — Real customer data */}
        {showPreview && (
          <div className="hidden lg:block">
            <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wider mb-2">Real Customer Preview</p>
            <PreviewWidget />
          </div>
        )}
      </div>
    </div>
  );
};

/* ── Main Page ── */
const TemplatesPage = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const redirectState = location.state || {};
  const isRedirect = !!redirectState.redirectToCampaign;

  const [templates, setTemplates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [mode, setMode] = useState('list'); // 'list' | 'create' | 'edit'
  const [editing, setEditing] = useState(null);
  const [saving, setSaving] = useState(false);
  const [filter, setFilter] = useState('all');
  const [showQuick, setShowQuick] = useState(true);

  // Auto-open create form if redirected from campaign page
  useEffect(() => {
    if (isRedirect) {
      setEditing(redirectState.prefilledSegment
        ? { name: '', content: '', segment: redirectState.prefilledSegment }
        : null);
      setMode('create');
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => { load(); }, []);

  const load = async () => {
    try { const r = await templatesAPI.list(); setTemplates(r.data.templates || []); }
    catch { toast.error('Failed to load templates'); }
    finally { setLoading(false); }
  };

  const handleSave = async (form) => {
    setSaving(true);
    try {
      const payload = {
        name: form.name,
        content: form.content,
        segment: form.segment || 'all',
        segments: form.segments || [form.segment || 'all'],
        shop_id: form.shop_id ? form.shop_id : null,
      };
      if (editing?.id) {
        await templatesAPI.update(editing.id, payload);
        toast.success('Template updated');
      } else {
        await templatesAPI.create(payload);
        toast.success('Template created');
      }
      setMode('list'); setEditing(null); await load();
      // If we came from campaign creator, navigate back
      if (isRedirect && redirectState.prefilledShopId) {
        navigate(`/campaign/new/${redirectState.prefilledShopId}`, { 
          replace: true, 
          state: { campaignState: redirectState.campaignState } 
        });
      }
    } catch { toast.error('Failed to save template'); }
    finally { setSaving(false); }
  };

  const handleDelete = async (id, e) => {
    e.stopPropagation();
    if (!window.confirm('Delete this template?')) return;
    try { await templatesAPI.delete(id); toast.success('Deleted'); await load(); }
    catch { toast.error('Failed to delete'); }
  };

  const handleDuplicate = async (t, e) => {
    e.stopPropagation();
    try {
      await templatesAPI.create({
        name: t.name + ' (Copy)',
        content: t.content,
        segment: t.segment || 'all',
        segments: t.segments || [t.segment || 'all'],
        shop_id: t.shop_id || null,
      });
      toast.success('Duplicated');
      await load();
    } catch { toast.error('Failed to duplicate'); }
  };

  const handleUseQuick = (qt) => {
    setEditing(null);
    setMode('create');
    // pre-fill via editing state trick
    setEditing({ name: qt.name, content: qt.content, segment: qt.segment, segments: [qt.segment] });
  };

  const filtered = filter === 'all'
    ? templates
    : templates.filter(t => {
        const segs = Array.isArray(t.segments) && t.segments.length > 0 ? t.segments : [t.segment || 'all'];
        return segs.includes(filter) || segs.includes('all') || t.segment === filter || t.segment === 'all';
      });
  const segMap = Object.fromEntries(segments.map(s => [s.value, s]));

  if (loading) return <div className="p-8 text-center text-muted-foreground animate-pulse">Loading templates…</div>;

  return (
    <div className="p-8 space-y-8 max-w-7xl mx-auto">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          {isRedirect && (
            <button
              onClick={() => navigate(`/campaign/new/${redirectState.prefilledShopId}`, { 
                replace: true, 
                state: { campaignState: redirectState.campaignState } 
              })}
              className="flex items-center gap-1 text-sm text-muted-foreground hover:text-white transition-colors mb-2"
            >
              <ArrowLeft className="w-3.5 h-3.5" /> Back to Campaign
            </button>
          )}
          <h1 className="text-4xl font-bold mb-1" style={{ fontFamily: 'Chivo, sans-serif' }}>Message Templates</h1>
          <p className="text-muted-foreground text-sm">{templates.length} templates · {SMART_VARS.length} smart personalisation variables</p>
        </div>
        {mode === 'list' && (
          <button onClick={() => { setEditing(null); setMode('create'); }}
            className="flex items-center gap-2 px-5 py-2.5 bg-[#3ECF8E] text-black font-semibold rounded-lg hover:bg-[#32B37A] transition-colors">
            <Plus className="w-4 h-4" />New Template
          </button>
        )}
      </div>

      {/* Form */}
      {(mode === 'create' || mode === 'edit') && (
        <TemplateForm
          initial={editing}
          defaultShopId={redirectState.prefilledShopId || ''}
          onSave={handleSave}
          onCancel={() => { setMode('list'); setEditing(null); }}
          saving={saving}
        />
      )}

      {mode === 'list' && (
        <>
          {/* Quick Templates */}
          <div className="bg-[#1C1C1C] border border-[#2E2E2E] rounded-xl overflow-hidden">
            <button onClick={() => setShowQuick(p => !p)}
              className="w-full flex items-center justify-between p-4 hover:bg-[#252525] transition-colors">
              <div className="flex items-center gap-2">
                <Sparkles className="w-4 h-4 text-[#F59E0B]" />
                <span className="font-semibold text-sm">Quick Starter Templates</span>
                <span className="text-xs text-muted-foreground bg-[#2E2E2E] px-2 py-0.5 rounded-full">{QUICK_TEMPLATES.length}</span>
              </div>
              {showQuick ? <ChevronUp className="w-4 h-4 text-muted-foreground" /> : <ChevronDown className="w-4 h-4 text-muted-foreground" />}
            </button>
            {showQuick && (
              <div className="border-t border-[#2E2E2E] p-4 grid grid-cols-1 md:grid-cols-2 gap-3">
                {QUICK_TEMPLATES.map(qt => {
                  const seg = segMap[qt.segment] || segMap.all;
                  const Icon = seg.icon;
                  return (
                    <div key={qt.name} className="flex items-start gap-3 bg-[#121212] rounded-lg p-3 border border-[#2E2E2E] hover:border-[#3ECF8E]/40 transition-colors group">
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2 mb-1">
                          <Icon className="w-3.5 h-3.5 flex-shrink-0" style={{ color: seg.color }} />
                          <span className="text-sm font-medium">{qt.name}</span>
                        </div>
                        <p className="text-xs text-muted-foreground line-clamp-2">{qt.content.substring(0, 100)}…</p>
                      </div>
                      <button onClick={() => handleUseQuick(qt)}
                        className="flex-shrink-0 px-3 py-1.5 text-xs font-medium bg-[#3ECF8E]/10 text-[#3ECF8E] border border-[#3ECF8E]/30 rounded-md hover:bg-[#3ECF8E]/20 transition-colors opacity-0 group-hover:opacity-100">
                        Use
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Filter + list */}
          <div>
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-xl font-bold" style={{ fontFamily: 'Chivo, sans-serif' }}>
                Your Templates <span className="text-muted-foreground font-normal text-base ml-2">({filtered.length})</span>
              </h2>
              <div className="flex gap-2">
                {segments.map(seg => {
                  const Icon = seg.icon;
                  const active = filter === seg.value;
                  return (
                    <button key={seg.value} onClick={() => setFilter(seg.value)}
                      className={`flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border text-xs font-medium transition-all ${active ? 'border-current' : 'border-[#2E2E2E] text-muted-foreground hover:border-[#3E3E3E]'}`}
                      style={active ? { color: seg.color, borderColor: seg.color, backgroundColor: seg.color + '18' } : {}}>
                      <Icon className="w-3.5 h-3.5" />
                      <span className="hidden sm:inline">{seg.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            {filtered.length === 0 ? (
              <div className="text-center py-16 bg-[#1C1C1C] border border-[#2E2E2E] rounded-xl">
                <FileText className="w-12 h-12 text-[#2E2E2E] mx-auto mb-3" />
                <p className="text-muted-foreground">{templates.length === 0 ? 'No templates yet — create your first one above!' : 'No templates for this segment'}</p>
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
                {filtered.map(t => {
                  const cardSegs = (Array.isArray(t.segments) && t.segments.length > 0 ? t.segments : [t.segment || 'all']);
                  // Extract variables used (supporting {{var | fallback}})
                  const usedVars = SMART_VARS.filter(v => new RegExp(`\\{\\{\\s*(?:#if\\s+)?${v.key}(?:\\s*\\|[^}]*)?\\s*\\}\\}`).test(t.content || ''));
                  return (
                    <div key={t.id} className="bg-[#1C1C1C] border border-[#2E2E2E] rounded-xl p-5 hover:border-[#3ECF8E]/40 transition-all group relative flex flex-col">
                      {/* Top */}
                      <div className="flex items-start justify-between mb-3">
                        <div className="flex-1 min-w-0">
                          <h3 className="font-semibold truncate mb-1">{t.name}</h3>
                          <div className="flex flex-wrap gap-1">
                            {cardSegs.map(sk => {
                              const sc = segMap[sk] || segMap.all;
                              const SIcon = sc.icon;
                              return (
                                <span key={sk} className="inline-flex items-center gap-1 text-[10px] font-medium px-2 py-0.5 rounded-full border"
                                  style={{ color: sc.color, borderColor: sc.color + '50', backgroundColor: sc.color + '15' }}>
                                  <SIcon className="w-2.5 h-2.5" />{sc.label}
                                </span>
                              );
                            })}
                            {!t.shop_id ? (
                              <span className="text-[10px] px-2 py-0.5 rounded-full bg-[#2E2E2E] text-gray-400">Shared</span>
                            ) : (
                              <span className="text-[10px] px-2 py-0.5 rounded-full bg-[#3ECF8E]/10 text-[#3ECF8E]">Shop-Scoped</span>
                            )}
                          </div>
                        </div>
                        {/* Actions */}
                        <div className="flex gap-1 opacity-0 group-hover:opacity-100 transition-opacity ml-2">
                          <button onClick={() => { setEditing(t); setMode('edit'); }}
                            className="p-1.5 hover:bg-[#2E2E2E] rounded-md transition-colors" title="Edit">
                            <Edit2 className="w-3.5 h-3.5 text-muted-foreground hover:text-white" />
                          </button>
                          <button onClick={(e) => handleDuplicate(t, e)}
                            className="p-1.5 hover:bg-[#2E2E2E] rounded-md transition-colors" title="Duplicate">
                            <Copy className="w-3.5 h-3.5 text-muted-foreground hover:text-white" />
                          </button>
                          <button onClick={(e) => handleDelete(t.id, e)}
                            className="p-1.5 hover:bg-red-500/10 rounded-md transition-colors" title="Delete">
                            <Trash2 className="w-3.5 h-3.5 text-red-400" />
                          </button>
                        </div>
                      </div>

                      {/* Content preview */}
                      <p className="text-xs text-muted-foreground line-clamp-3 flex-1 mb-3">{t.content}</p>

                      {/* Variables used */}
                      {usedVars.length > 0 && (
                        <div className="flex flex-wrap gap-1">
                          {usedVars.map(v => (
                            <span key={v.key} className="text-[10px] px-1.5 py-0.5 rounded font-mono"
                              style={{ backgroundColor: v.color + '18', color: v.color }}>
                              {`{{${v.key}}}`}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
};

export default TemplatesPage;
