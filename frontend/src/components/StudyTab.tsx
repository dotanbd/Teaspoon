import { useCallback, useEffect, useMemo, useState } from 'react';
import { BookOpen, Check, Clock, Loader2, Plus } from 'lucide-react';
import { API_BASE_URL } from './AdminDashboard';

// Study tab — owner-only for now. The backend enforces this on every
// /api/v2/study/* endpoint (STUDY_TAB_OWNER_ONLY in backend/main.py);
// App.tsx only renders this tab for the owner role. To open it to all
// users later: flip that backend constant and drop the role check in App.

type Stage = 'watch' | 'map' | 'solve' | 'mix';
const STAGES: { key: Stage; label: string }[] = [
  { key: 'watch', label: 'צפייה' },
  { key: 'map', label: 'מפה' },
  { key: 'solve', label: 'פתרון' },
  { key: 'mix', label: 'ערבוב' },
];
const CONFIDENCE_LABEL: Record<string, string> = {
  behind: 'מאחור',
  ok: 'בסדר',
  confident: 'בטוח',
};

interface StudyTopic { id: number; title: string; watch: boolean; map: boolean; solve: boolean; mix: boolean; }
interface StudyCourse {
  id: number; code: string; name: string; label: string | null; exam_date: string | null;
  confidence: string; current_position: string; next_action: string; stage: Stage;
  resources: string; last_session_at: string | null; topics: StudyTopic[];
}
interface StudySession { id: number; course_id: number; stage: Stage; minutes: number; note: string; created_at: string | null; }
// Minimal slice of the assignments API (same shape App.tsx uses).
interface AssignmentLite {
  id: number; title: string; course_code: string;
  deadline: string; is_completed: boolean;
}

function daysUntil(dateStr: string | null): number | null {
  if (!dateStr) return null;
  const exam = new Date(dateStr + 'T00:00:00');
  const today = new Date(); today.setHours(0, 0, 0, 0);
  return Math.round((exam.getTime() - today.getTime()) / 86400000);
}

// Course codes may differ in leading zeros between the study seed
// (e.g. "0440105") and assignments ("440105"); compare digit-normalized.
function normalizeCode(code: string): string {
  const digits = (code || '').replace(/\D/g, '').replace(/^0+/, '');
  return digits || (code || '').trim();
}

interface NearestAssignment { title: string; days: number; }

// Nearest OPEN assignment for a course (completed excluded; unmatched
// course = null). Deadline is the official one, not recommended_deadline.
function nearestAssignment(course: StudyCourse, assignments: AssignmentLite[]): NearestAssignment | null {
  const code = normalizeCode(course.code);
  let best: NearestAssignment | null = null;
  for (const a of assignments) {
    if (a.is_completed || normalizeCode(a.course_code) !== code) continue;
    const when = new Date(a.deadline);
    if (Number.isNaN(when.getTime())) continue;
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const dueDay = new Date(when); dueDay.setHours(0, 0, 0, 0);
    const days = Math.round((dueDay.getTime() - today.getTime()) / 86400000);
    if (!best || days < best.days) best = { title: a.title, days };
  }
  return best;
}

// Assignment urgency boost, capped at 45 so a deadline can lift a course
// into the next blocks without permanently swamping exam/confidence
// (existing terms max out around 90 + 30 + 30). Overdue or due
// today/tomorrow = full 45; then decays linearly to 0 at 14 days out,
// so a deadline 3 weeks away adds nothing yet.
function assignmentBoost(nearest: NearestAssignment | null): number {
  if (!nearest) return 0;
  if (nearest.days <= 1) return 45;
  if (nearest.days >= 14) return 0;
  return 45 * (14 - nearest.days) / 13;
}

function assignmentBadge(nearest: NearestAssignment | null): string | null {
  if (!nearest || nearest.days >= 14) return null;
  if (nearest.days < 0) return `מטלה באיחור ${-nearest.days} ימים`;
  if (nearest.days === 0) return 'מטלה היום';
  if (nearest.days === 1) return 'מטלה מחר';
  return `מטלה בעוד ${nearest.days} ימים`;
}

// Next-block ranking: sooner exam, lower confidence, longer untouched and
// a nearer open assignment deadline all push a course up.
function rankScore(course: StudyCourse, assignments: AssignmentLite[]): number {
  const days = daysUntil(course.exam_date);
  const examScore = days === null ? 0 : Math.max(0, 90 - days);
  const confidenceScore = course.confidence === 'behind' ? 30 : course.confidence === 'ok' ? 10 : 0;
  const staleDays = course.last_session_at
    ? Math.min(30, (Date.now() - new Date(course.last_session_at).getTime()) / 86400000)
    : 30;
  return examScore + confidenceScore + staleDays
    + assignmentBoost(nearestAssignment(course, assignments));
}

export default function StudyTab({ token }: { token: string }) {
  const [courses, setCourses] = useState<StudyCourse[]>([]);
  const [sessions, setSessions] = useState<StudySession[]>([]);
  const [assignments, setAssignments] = useState<AssignmentLite[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<number | null>(null);
  const [logCourseId, setLogCourseId] = useState<number | null>(null);
  const [logStage, setLogStage] = useState<Stage>('solve');
  const [logMinutes, setLogMinutes] = useState('45');
  const [logNote, setLogNote] = useState('');
  const [newTopic, setNewTopic] = useState<Record<number, string>>({});

  const headers = useMemo(() => ({
    'Authorization': `Bearer ${token}`,
    'Content-Type': 'application/json',
  }), [token]);

  const fetchState = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE_URL}/study/state`, { headers });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `שגיאה ${res.status}`);
      }
      const data = await res.json();
      setCourses(data.courses || []);
      setSessions(data.sessions || []);
      setError(null);
      // Assignments only feed the ranking boost; a failure here must not
      // break the tab, so it is best-effort and silent.
      try {
        const aRes = await fetch(`${API_BASE_URL}/assignments`, { headers });
        if (aRes.ok) setAssignments(await aRes.json());
      } catch { /* ranking without assignment boost */ }
    } catch (err: any) {
      setError(err.message || 'לא הצלחנו לטעון את נתוני הלמידה');
    } finally {
      setLoading(false);
    }
  }, [headers]);

  useEffect(() => { fetchState(); }, [fetchState]);

  const ranked = useMemo(
    () => [...courses].sort((a, b) => rankScore(b, assignments) - rankScore(a, assignments)),
    [courses, assignments]);
  const nextBlocks = ranked.slice(0, 3);

  const toggleTopic = async (course: StudyCourse, topic: StudyTopic, stage: Stage) => {
    const done = !topic[stage];
    setCourses(prev => prev.map(c => c.id !== course.id ? c : {
      ...c, topics: c.topics.map(t => t.id === topic.id ? { ...t, [stage]: done } : t),
    }));
    const res = await fetch(`${API_BASE_URL}/study/topics/${topic.id}`, {
      method: 'PUT', headers, body: JSON.stringify({ stage, done }),
    });
    if (!res.ok) { alert('העדכון נכשל, מרענן…'); fetchState(); }
  };

  const updateCourse = async (course: StudyCourse, patch: Partial<StudyCourse>) => {
    setCourses(prev => prev.map(c => c.id === course.id ? { ...c, ...patch } : c));
    const res = await fetch(`${API_BASE_URL}/study/courses/${course.id}`, {
      method: 'PUT', headers, body: JSON.stringify(patch),
    });
    if (!res.ok) { alert('העדכון נכשל, מרענן…'); fetchState(); }
  };

  const addTopic = async (course: StudyCourse) => {
    const title = (newTopic[course.id] || '').trim();
    if (!title) return;
    const res = await fetch(`${API_BASE_URL}/study/courses/${course.id}/topics`, {
      method: 'POST', headers, body: JSON.stringify({ title }),
    });
    if (res.ok) { setNewTopic(prev => ({ ...prev, [course.id]: '' })); fetchState(); }
    else alert('הוספת הנושא נכשלה');
  };

  const logSession = async () => {
    const courseId = logCourseId ?? nextBlocks[0]?.id;
    if (!courseId) return;
    const res = await fetch(`${API_BASE_URL}/study/sessions`, {
      method: 'POST', headers,
      body: JSON.stringify({
        course_id: courseId, stage: logStage,
        minutes: parseInt(logMinutes, 10) || 0, note: logNote.trim(),
      }),
    });
    if (res.ok) { setLogNote(''); fetchState(); }
    else alert('רישום הבלוק נכשל');
  };

  if (loading) {
    return <div className="w-full flex justify-center py-16"><Loader2 className="w-8 h-8 animate-spin text-rose-500" /></div>;
  }
  if (error) {
    return (
      <div className="w-full bg-white dark:bg-slate-800 rounded-2xl p-6 shadow-sm border border-slate-200 dark:border-slate-700 text-center">
        <p className="font-bold text-slate-800 dark:text-slate-100">הלשונית לא זמינה</p>
        <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">{error}</p>
      </div>
    );
  }

  return (
    <div className="w-full flex flex-col gap-4 sm:gap-6 animate-in fade-in duration-300">
      <div>
        <h1 className="text-xl sm:text-2xl font-black text-slate-900 dark:text-white flex items-center gap-2">
          <BookOpen className="w-5 h-5 sm:w-6 sm:h-6 text-rose-500" /> למידה
        </h1>
        <p className="text-xs sm:text-sm text-slate-500 dark:text-slate-400 mt-1">
          צפייה ← מפה ← פתרון ← ערבוב. הבלוקים הבאים מדורגים לפי קרבת מבחן, ביטחון, זמן מאז נגעת בקורס ומועד הגשה קרוב.
        </p>
      </div>

      {/* Next 3 blocks */}
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {nextBlocks.map((course, i) => {
          const days = daysUntil(course.exam_date);
          const nearest = nearestAssignment(course, assignments);
          const badge = assignmentBadge(nearest);
          return (
            <div key={course.id} className="bg-white dark:bg-slate-800 rounded-2xl p-4 shadow-sm border border-rose-200/60 dark:border-rose-800/50">
              <div className="flex items-center justify-between">
                <span className="text-xs font-black text-rose-500">בלוק #{i + 1}</span>
                {days !== null && <span className="text-xs font-bold text-slate-500 dark:text-slate-400">מבחן בעוד {days} ימים</span>}
              </div>
              <p className="font-black text-slate-900 dark:text-white mt-1">{course.label || course.name}</p>
              {badge && (
                <span title={nearest?.title} className="inline-block mt-1 text-xs font-bold rounded-full px-2 py-0.5 bg-amber-50 dark:bg-amber-900/30 text-amber-700 dark:text-amber-400">
                  {badge}
                </span>
              )}
              <p className="text-sm text-slate-600 dark:text-slate-300 mt-1">{course.next_action || '—'}</p>
              <button
                onClick={() => { setLogCourseId(course.id); setLogStage(course.stage); setExpandedId(course.id); }}
                className="mt-3 text-xs font-bold bg-rose-50 dark:bg-rose-900/30 text-rose-600 dark:text-rose-400 border border-rose-200 dark:border-rose-800 rounded-full px-3 py-1.5 hover:bg-rose-100 dark:hover:bg-rose-900/50 transition-colors"
              >
                רשום בלוק לקורס הזה
              </button>
            </div>
          );
        })}
      </div>

      {/* Log session */}
      <div className="bg-white dark:bg-slate-800 rounded-2xl p-4 shadow-sm border border-slate-200 dark:border-slate-700 flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400">
          קורס
          <select
            value={logCourseId ?? nextBlocks[0]?.id ?? ''}
            onChange={e => setLogCourseId(parseInt(e.target.value, 10))}
            className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm text-slate-800 dark:text-slate-100"
          >
            {courses.map(c => <option key={c.id} value={c.id}>{c.label || c.name}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400">
          שלב
          <select
            value={logStage}
            onChange={e => setLogStage(e.target.value as Stage)}
            className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm text-slate-800 dark:text-slate-100"
          >
            {STAGES.map(s => <option key={s.key} value={s.key}>{s.label}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400">
          דקות
          <input
            type="number" min="0" value={logMinutes}
            onChange={e => setLogMinutes(e.target.value)}
            className="w-20 bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm text-slate-800 dark:text-slate-100"
          />
        </label>
        <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400 flex-1 min-w-[160px]">
          הערה
          <input
            value={logNote} onChange={e => setLogNote(e.target.value)}
            placeholder="איפה נתקעת?"
            className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm text-slate-800 dark:text-slate-100"
          />
        </label>
        <button
          onClick={logSession}
          className="flex items-center gap-1.5 bg-rose-500 hover:bg-rose-600 text-white text-sm font-bold rounded-full px-4 py-2 transition-colors shadow-sm"
        >
          <Clock className="w-4 h-4" /> סיימתי בלוק
        </button>
        {sessions.length > 0 && (
          <p className="w-full text-xs text-slate-500 dark:text-slate-400">
            אחרון: {courses.find(c => c.id === sessions[0].course_id)?.label || ''} · {STAGES.find(s => s.key === sessions[0].stage)?.label} · {sessions[0].minutes} דק׳
            {sessions[0].note ? ` · ${sessions[0].note}` : ''}
          </p>
        )}
      </div>

      {/* Course cards */}
      {ranked.map(course => {
        const days = daysUntil(course.exam_date);
        const nearest = nearestAssignment(course, assignments);
        const badge = assignmentBadge(nearest);
        const doneCells = course.topics.reduce(
          (n, t) => n + STAGES.filter(s => t[s.key]).length, 0);
        const totalCells = course.topics.length * STAGES.length;
        const expanded = expandedId === course.id;
        return (
          <div key={course.id} className="bg-white dark:bg-slate-800 rounded-2xl p-4 sm:p-6 shadow-sm border border-slate-200 dark:border-slate-700">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="font-black text-slate-900 dark:text-white">{course.name}</h2>
              <span className="text-xs font-bold text-slate-400">{course.code}</span>
              {days !== null && (
                <span className={`text-xs font-bold rounded-full px-2 py-0.5 ${days <= 45 ? 'bg-rose-50 dark:bg-rose-900/30 text-rose-600 dark:text-rose-400' : 'bg-slate-100 dark:bg-slate-700 text-slate-500 dark:text-slate-300'}`}>
                  מבחן {course.exam_date} · עוד {days} ימים
                </span>
              )}
              <span className="text-xs font-bold bg-slate-100 dark:bg-slate-700 text-slate-500 dark:text-slate-300 rounded-full px-2 py-0.5">
                {CONFIDENCE_LABEL[course.confidence] || course.confidence}
              </span>
              {badge && (
                <span title={nearest?.title} className="text-xs font-bold rounded-full px-2 py-0.5 bg-amber-50 dark:bg-amber-900/30 text-amber-700 dark:text-amber-400">
                  {badge}
                </span>
              )}
              <span className="text-xs text-slate-400 ms-auto">{doneCells}/{totalCells} תאים</span>
            </div>
            <div className="h-2 bg-slate-100 dark:bg-slate-700 rounded-full mt-3 overflow-hidden">
              <div className="h-full bg-rose-500 rounded-full transition-all"
                   style={{ width: totalCells ? `${(doneCells / totalCells) * 100}%` : '0%' }} />
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mt-4">
              <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400">
                איפה אני
                <textarea
                  defaultValue={course.current_position} rows={2}
                  onBlur={e => { if (e.target.value !== course.current_position) updateCourse(course, { current_position: e.target.value }); }}
                  className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm font-normal text-slate-800 dark:text-slate-100"
                />
              </label>
              <label className="flex flex-col gap-1 text-xs font-bold text-slate-500 dark:text-slate-400">
                הפעולה הבאה
                <textarea
                  defaultValue={course.next_action} rows={2}
                  onBlur={e => { if (e.target.value !== course.next_action) updateCourse(course, { next_action: e.target.value }); }}
                  className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm font-normal text-slate-800 dark:text-slate-100"
                />
              </label>
            </div>
            <div className="flex flex-wrap items-center gap-2 mt-3">
              <select
                value={course.confidence}
                onChange={e => updateCourse(course, { confidence: e.target.value })}
                className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-1.5 text-xs font-bold text-slate-700 dark:text-slate-200"
              >
                {Object.entries(CONFIDENCE_LABEL).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
              </select>
              <select
                value={course.stage}
                onChange={e => updateCourse(course, { stage: e.target.value as Stage })}
                className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-1.5 text-xs font-bold text-slate-700 dark:text-slate-200"
              >
                {STAGES.map(s => <option key={s.key} value={s.key}>שלב: {s.label}</option>)}
              </select>
              {course.resources && <span className="text-xs text-slate-400">{course.resources}</span>}
              <button
                onClick={() => setExpandedId(expanded ? null : course.id)}
                className="ms-auto text-xs font-bold text-rose-600 dark:text-rose-400 hover:underline"
              >
                {expanded ? 'סגור נושאים' : `נושאים (${course.topics.length})`}
              </button>
            </div>

            {expanded && (
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="text-xs text-slate-400">
                      <th className="text-start font-bold py-1">נושא</th>
                      {STAGES.map(s => <th key={s.key} className="font-bold py-1 w-14">{s.label}</th>)}
                    </tr>
                  </thead>
                  <tbody>
                    {course.topics.map(topic => (
                      <tr key={topic.id} className="border-t border-slate-100 dark:border-slate-700/60">
                        <td className="py-1.5 pe-2 text-slate-700 dark:text-slate-200">{topic.title}</td>
                        {STAGES.map(s => (
                          <td key={s.key} className="py-1.5 text-center">
                            <button
                              onClick={() => toggleTopic(course, topic, s.key)}
                              aria-label={`${s.label}: ${topic.title}`}
                              className={`w-6 h-6 rounded-md border inline-flex items-center justify-center transition-colors ${topic[s.key]
                                ? 'bg-rose-500 border-rose-500 text-white'
                                : 'border-slate-300 dark:border-slate-600 text-transparent hover:border-rose-400'}`}
                            >
                              <Check className="w-4 h-4" />
                            </button>
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="flex gap-2 mt-3">
                  <input
                    value={newTopic[course.id] || ''}
                    onChange={e => setNewTopic(prev => ({ ...prev, [course.id]: e.target.value }))}
                    onKeyDown={e => { if (e.key === 'Enter') addTopic(course); }}
                    placeholder="נושא חדש…"
                    className="flex-1 bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-2 text-sm text-slate-800 dark:text-slate-100"
                  />
                  <button
                    onClick={() => addTopic(course)}
                    className="flex items-center gap-1 text-sm font-bold bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-200 rounded-lg px-3 py-2 hover:bg-slate-200 dark:hover:bg-slate-600 transition-colors"
                  >
                    <Plus className="w-4 h-4" /> הוסף
                  </button>
                </div>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
