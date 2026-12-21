ALTER TABLE stock_movements MODIFY COLUMN movement_type
  ENUM('received','sold','dispensed','damaged','expired','adjustment_in',
       'adjustment_out','returned_to_supplier','bulk_import','barcode_scan') NOT NULL;

CREATE TABLE pharmacy_scan_sessions (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  session_key CHAR(36) NOT NULL,
  created_by INT NOT NULL,
  status ENUM('saving','saved') NOT NULL DEFAULT 'saving',
  result_json JSON NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  saved_at DATETIME NULL,
  UNIQUE KEY uq_pharmacy_scan_session_key (session_key),
  INDEX idx_pharmacy_scan_user_time (created_by, created_at),
  FOREIGN KEY (created_by) REFERENCES users(id)
) ENGINE=InnoDB;
