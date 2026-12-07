type Status = "ready" | "pending";

type StatusCardProps = {
  title: string;
  description: string;
  status: Status;
};

export function StatusCard({ title, description, status }: StatusCardProps) {
  return (
    <article className="status-card">
      <div className="status-card__header">
        <span className={`status-dot status-dot--${status}`} aria-hidden="true" />
        <h3>{title}</h3>
      </div>
      <p>{description}</p>
      <span className={`status-label status-label--${status}`}>
        {status === "ready" ? "Ready" : "Next phase"}
      </span>
    </article>
  );
}
