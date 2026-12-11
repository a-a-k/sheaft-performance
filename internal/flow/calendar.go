package flow

// A cohort retains its replica and client-age bin while waiting for the shared DB.
type cohort struct {
	branch, n int
	birth     int64
	measured  bool
}
type event struct {
	at    int64
	order uint64
	node  int
	work  cohort
}

func before(a, b event) bool { return a.at < b.at || (a.at == b.at && a.order < b.order) }

type calendar struct {
	items    []event
	sequence uint64
}

func (q *calendar) add(at int64, node int, w cohort) {
	q.sequence++
	e := event{at: at, order: q.sequence, node: node, work: w}
	i := len(q.items)
	q.items = append(q.items, e)
	for i > 0 {
		p := (i - 1) / 2
		if !before(e, q.items[p]) {
			break
		}
		q.items[i] = q.items[p]
		i = p
	}
	q.items[i] = e
}
func (q *calendar) pop() event {
	first := q.items[0]
	last := len(q.items) - 1
	e := q.items[last]
	q.items = q.items[:last]
	if last == 0 {
		return first
	}
	i := 0
	for 2*i+1 < last {
		j := 2*i + 1
		if j+1 < last && before(q.items[j+1], q.items[j]) {
			j++
		}
		if !before(q.items[j], e) {
			break
		}
		q.items[i] = q.items[j]
		i = j
	}
	q.items[i] = e
	return first
}

type fifo struct {
	items []cohort
	head  int
}

func (q *fifo) put(w cohort, merge bool) {
	if merge && len(q.items) > q.head {
		t := &q.items[len(q.items)-1]
		if t.branch == w.branch && t.birth == w.birth && t.measured == w.measured {
			t.n += w.n
			return
		}
	}
	q.items = append(q.items, w)
}
func (q *fifo) take(maximum int) cohort {
	t := &q.items[q.head]
	w := *t
	w.n = min(w.n, maximum)
	t.n -= w.n
	if t.n == 0 {
		q.head++
		if q.head == len(q.items) {
			q.items = q.items[:0]
			q.head = 0
		} else if q.head >= 1024 && q.head >= len(q.items)/2 {
			q.items = q.items[:copy(q.items, q.items[q.head:])]
			q.head = 0
		}
	}
	return w
}
