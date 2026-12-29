// Package metrics：不引第三方依赖的轻量 Prometheus 文本指标。
//
// 只支持本项目用到的东西：counter / gauge / histogram（固定桶），
// 输出 Prometheus text exposition v0.0.4。够用且零依赖；以后要换
// prometheus/client_golang，只需要替换这一层，调用点不动。
package metrics

import (
	"fmt"
	"io"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
)

// 默认桶：请求时长主要落在 10ms~90s 之间（真实 LLM 查询 8~40s）。
var defaultBuckets = []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300}

type histo struct {
	buckets []float64
	counts  []uint64 // 每个桶（<= 上界）的累计计数
	sum     float64
	count   uint64
}

func newHisto(buckets []float64) *histo {
	return &histo{buckets: buckets, counts: make([]uint64, len(buckets))}
}

func (h *histo) observe(v float64) {
	for i, b := range h.buckets {
		if v <= b {
			h.counts[i]++
		}
	}
	h.sum += v
	h.count++
}

type seriesKey struct {
	name   string
	labels string
}

type Registry struct {
	mu        sync.Mutex
	counters  map[seriesKey]float64
	gauges    map[seriesKey]float64
	histogram map[seriesKey]*histo
	help      map[string]string
	typ       map[string]string
}

func NewRegistry() *Registry {
	return &Registry{
		counters:  make(map[seriesKey]float64),
		gauges:    make(map[seriesKey]float64),
		histogram: make(map[seriesKey]*histo),
		help:      make(map[string]string),
		typ:       make(map[string]string),
	}
}

// labels 用有序 slice 传入，保证同一组标签渲染稳定（map 遍历顺序不稳定）。
type Label struct{ K, V string }

func labelString(labels []Label) string {
	if len(labels) == 0 {
		return ""
	}
	parts := make([]string, 0, len(labels))
	for _, l := range labels {
		parts = append(parts, fmt.Sprintf("%s=%q", l.K, l.V))
	}
	return "{" + strings.Join(parts, ",") + "}"
}

func (r *Registry) declare(name, typ, help string) {
	if _, ok := r.typ[name]; !ok {
		r.typ[name] = typ
		r.help[name] = help
	}
}

func (r *Registry) Inc(name string, labels ...Label) {
	r.Add(name, 1, labels...)
}

func (r *Registry) Add(name string, delta float64, labels ...Label) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.declare(name, "counter", "")
	r.counters[seriesKey{name, labelString(labels)}] += delta
}

// GaugeAdd 改一个 gauge 的当前值（可正可负）。
func (r *Registry) GaugeAdd(name string, delta float64, labels ...Label) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.declare(name, "gauge", "")
	r.gauges[seriesKey{name, labelString(labels)}] += delta
}

func (r *Registry) Observe(name string, v float64, labels ...Label) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.declare(name, "histogram", "")
	key := seriesKey{name, labelString(labels)}
	h, ok := r.histogram[key]
	if !ok {
		h = newHisto(defaultBuckets)
		r.histogram[key] = h
	}
	h.observe(v)
}

// WriteTo 输出 Prometheus text format。按 metric 名排序，方便稳定 diff 与测试。
func (r *Registry) WriteTo(w io.Writer) error {
	r.mu.Lock()
	defer r.mu.Unlock()

	names := make([]string, 0, len(r.typ))
	for n := range r.typ {
		names = append(names, n)
	}
	sort.Strings(names)

	for _, n := range names {
		help := r.help[n]
		if help != "" {
			if _, err := fmt.Fprintf(w, "# HELP %s %s\n", n, help); err != nil {
				return err
			}
		}
		if _, err := fmt.Fprintf(w, "# TYPE %s %s\n", n, r.typ[n]); err != nil {
			return err
		}
		switch r.typ[n] {
		case "counter":
			for _, s := range r.sortedSeries(n, r.counters) {
				if _, err := fmt.Fprintf(w, "%s%s %s\n", s.name, s.labels, strconv.FormatFloat(s.value, 'f', -1, 64)); err != nil {
					return err
				}
			}
		case "gauge":
			for _, s := range r.sortedSeries(n, r.gauges) {
				if _, err := fmt.Fprintf(w, "%s%s %s\n", s.name, s.labels, strconv.FormatFloat(s.value, 'f', -1, 64)); err != nil {
					return err
				}
			}
		case "histogram":
			keys := make([]seriesKey, 0)
			for k := range r.histogram {
				if k.name == n {
					keys = append(keys, k)
				}
			}
			sort.Slice(keys, func(i, j int) bool { return keys[i].labels < keys[j].labels })
			for _, k := range keys {
				h := r.histogram[k]
				for i, b := range h.buckets {
					lb := labelStringWith(k.labels, "le", strconv.FormatFloat(b, 'f', -1, 64))
					if _, err := fmt.Fprintf(w, "%s_bucket%s %d\n", n, lb, h.counts[i]); err != nil {
						return err
					}
				}
				lbInf := labelStringWith(k.labels, "le", "+Inf")
				if _, err := fmt.Fprintf(w, "%s_bucket%s %d\n", n, lbInf, h.count); err != nil {
					return err
				}
				if _, err := fmt.Fprintf(w, "%s_sum%s %s\n", n, k.labels, strconv.FormatFloat(h.sum, 'f', -1, 64)); err != nil {
					return err
				}
				if _, err := fmt.Fprintf(w, "%s_count%s %d\n", n, k.labels, h.count); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

type namedSeries struct {
	name   string
	labels string
	value  float64
}

func (r *Registry) sortedSeries(name string, m map[seriesKey]float64) []namedSeries {
	out := make([]namedSeries, 0)
	for k, v := range m {
		if k.name == name {
			out = append(out, namedSeries{name: k.name, labels: k.labels, value: v})
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].labels < out[j].labels })
	return out
}

// labelStringWith 在已有 {a="b"} 里追加一个标签。
func labelStringWith(base, k, v string) string {
	extra := fmt.Sprintf("%s=%q", k, v)
	if base == "" {
		return "{" + extra + "}"
	}
	return strings.TrimSuffix(base, "}") + "," + extra + "}"
}

// Handler 返回一个 /metrics HTTP handler。
func (r *Registry) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		_ = r.WriteTo(w)
	})
}
