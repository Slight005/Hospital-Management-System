CREATE TABLE medicine_clearances (
  id INT AUTO_INCREMENT PRIMARY KEY,
  clearance_no VARCHAR(20) NOT NULL UNIQUE,
  clearing_date DATE NOT NULL,
  lines_cleared INT NOT NULL,
  revenue DECIMAL(12,2) NOT NULL,
  cost DECIMAL(12,2) NOT NULL,
  notes VARCHAR(255) NULL,
  cleared_by INT NOT NULL,
  cleared_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (cleared_by) REFERENCES users(id)
) ENGINE=InnoDB;

ALTER TABLE invoice_items ADD COLUMN clearance_id INT NULL,
  ADD INDEX idx_item_clearance (clearance_id),
  ADD CONSTRAINT fk_item_clearance FOREIGN KEY (clearance_id) REFERENCES medicine_clearances(id);

INSERT INTO doc_sequences (name, prefix, padding) VALUES ('clearance', 'CLR-', 5);
