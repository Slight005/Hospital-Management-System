ALTER TABLE visits
  ADD COLUMN workflow_status ENUM('awaiting_consultation','awaiting_investigation',
                                  'investigation_completed','visit_completed')
  NOT NULL DEFAULT 'awaiting_consultation';

ALTER TABLE visits ADD COLUMN adjustment_reason VARCHAR(500) NULL;

UPDATE visits SET workflow_status = 'visit_completed' WHERE status = 'closed';

CREATE INDEX idx_visit_workflow ON visits (workflow_status, visit_datetime);
