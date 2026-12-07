Pod::Spec.new do |spec|
  spec.name = 'ElixirSupportPreview'
  spec.version = '1.0.0'
  spec.summary = 'Private PDF preview for support attachments'
  spec.homepage = 'https://elixirpeptide.com'
  spec.license = { :type => 'Proprietary' }
  spec.author = 'Elixir Peptide'
  spec.source = { :path => '.' }
  spec.platform = :ios, '15.1'
  spec.swift_version = '5.9'
  spec.static_framework = true
  spec.source_files = '*.swift'
  spec.framework = 'PDFKit'
  spec.dependency 'ExpoModulesCore'
end
