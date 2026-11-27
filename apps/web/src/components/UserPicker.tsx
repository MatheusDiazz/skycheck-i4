import { useRoster } from "../hooks/useM4";
import { useUser } from "../store/user";

/** Demo "who are you" picker (name + role from /api/roster). Not authentication. */
export function UserPicker() {
  const roster = useRoster();
  const user = useUser((s) => s.user);
  const setUser = useUser((s) => s.setUser);
  return (
    <label className="user-picker">
      <span className="muted">User: </span>
      <select
        data-testid="user-picker"
        value={user?.name ?? ""}
        onChange={(e) => setUser(roster.data?.find((r) => r.name === e.target.value) ?? null)}
      >
        <option value="">Who are you?</option>
        {user && !roster.data?.some((r) => r.name === user.name) && (
          <option value={user.name}>
            {user.name} ({user.role})
          </option>
        )}
        {(roster.data ?? []).map((r) => (
          <option key={r.name} value={r.name}>
            {r.name} ({r.role})
          </option>
        ))}
      </select>
    </label>
  );
}
